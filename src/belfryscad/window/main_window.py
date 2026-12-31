import sys
from PySide6.QtWidgets import (
    QMainWindow, QWidget, QVBoxLayout,
    QTabBar, QStackedWidget, QPlainTextEdit, QToolBar, QStatusBar,
    QLabel, QMessageBox, QFileDialog, QDockWidget, QApplication, QMenu, QDialog,
    QSizePolicy, QSplitter,
)
from PySide6.QtGui import (QAction, QColor, QCursor, QDesktopServices, QKeySequence, QFont,
                           QIcon, QShortcut, QUndoCommand, QUndoGroup,
                           QUndoStack, QTextCursor)
from PySide6.QtCore import (Qt, QProcess, QSize, QSettings, QThread, QObject, QTimer, QUrl,
                            Signal, Slot)
from belfryscad.settings import app_settings, backups_dir
import copy
from dataclasses import dataclass, field
import os
import tempfile
import threading
import time

from belfryscad import exporters
from belfryscad.drop_files import statement_for
from belfryscad.window import cursors
from belfryscad.window import aspect_frame
from belfryscad.window.editor import CodeEditor
from belfryscad.qt_positions import qt_length
from belfryscad import overrides, scad_temp
from belfryscad.window.console import ConsoleWidget
from belfryscad.export_name import default_export_name, resolve_export_name, seed_params
from belfryscad.window.ui_colors import (apply_themed_icon, document_tab_style,
                                         on_appearance_change, themed_icon)
from belfryscad.engine.renderer import FLAT_PREVIEW_HEIGHT, as_rendered
from belfryscad.window.viewport import Viewport
from belfryscad.window.scad_format import (comment_lines, extrude_edit, extrude_is_centered,
                                           find_extrude_call, transform_edit)
from belfryscad.window.debugger import (DEBUG_SHORTCUTS, DebuggerPane, DebugSession,
                                        _pretty_assignment)
from belfryscad.window.animate import AnimatePane
from belfryscad.window.customizer import CustomizerPane
from belfryscad.window.ai_chat import AIChatPane
from belfryscad.window.testing import TestingPane
from belfryscad.window.docs_pane import DocsPane
from belfryscad.window.about import open_documentation, open_issue_tracker, show_about_dialog
from belfryscad.window.update_check import check_for_updates
from belfryscad.window.release_notes import show_release_notes
from belfryscad.window.export_options import ask_export_options, export_kwargs, saved_values
from belfryscad.window.color_list import ColorListPane
from belfryscad.window.font_list import show_font_list
from belfryscad.memory_relief import release_free_memory
from belfryscad.window.preferences import (PreferencesDialog, load_preference,
                                           parse_guide_columns, save_preferences)
from belfryscad.window.color_themes import COLOR_THEMES, DEFAULT_COLOR_THEME, all_themes
from belfryscad.window.document_manager import get_document_manager

import json
import re
from belfryscad.eval_stack import EVAL_STACK_BYTES
from pathlib import Path
from typing import Optional

_ICONS_DIR = Path(__file__).parent.parent / "resources" / "icons"


# Export formats, in dialog order -- the first is what the dialog opens on.
# 3MF leads because it is the only one that carries colour, separate objects
# and per-triangle colour at once, i.e. everything split_bodies_for_export
# produces; STL keeps none of it.
# Every format there is, 3MF first because it is the default
# and STL second because it is what most people reach for. The rest follow
# the writer table's own order. This list must stay equal (as a set) to
# exporters.export_extensions(): a format missing here cannot
# be chosen OR typed, because _resolve_export_format only recognises
# suffixes it contains -- typing "part.off" while OFF was absent produced
# "part.off.3mf".
_EXPORT_FORMATS = (
    ("3MF Files (*.3mf)", ".3mf"),
    ("STL Files (*.stl)", ".stl"),
    ("OBJ Files (*.obj)", ".obj"),
    ("AMF Files (*.amf)", ".amf"),
    ("OFF Files (*.off)", ".off"),
    ("PLY Files (*.ply)", ".ply"),
    # The 2D formats: a model that is all 2D, written at 1:1 in millimetres
    # so a print (or a cut) of it measures what the script says. Exporting
    # anything 3D to any of them fails, as it does in OpenSCAD. PDF's page
    # setup and SVG's stroke are asked after the save dialog
    # (window/export_options.py); DXF has nothing to ask.
    ("SVG Files (*.svg)", ".svg"),
    ("PDF Files (*.pdf)", ".pdf"),
    ("DXF Files (*.dxf)", ".dxf"),
    ("VRML Files (*.wrl)", ".wrl"),
    ("X3D Files (*.x3d)", ".x3d"),
    # A scene for POV-Ray to render, not a mesh for a machine: framed by the
    # viewport's camera as it stands at export time (_export).
    ("POV-Ray Files (*.pov)", ".pov"),
    # The model as plain OpenSCAD calls, exact shapes and all.
    ("OpenSCAD CSG Files (*.csg)", ".csg"),
    # Not the evaluator's: an installed FreeCAD writes it (step_export.py).
    ("STEP Files (*.step)", ".step"),
)


def _offered_formats() -> tuple:
    """_EXPORT_FORMATS less what cannot be written here: STEP needs FreeCAD.
    Typing ".step" still means STEP, and gets told so."""
    from belfryscad import step_export
    return _EXPORT_FORMATS if step_export.find_freecad() else tuple(f for f in _EXPORT_FORMATS if f[1] != ".step")


def redo_shortcuts() -> list:
    """Every key that should mean Redo, on every platform.

    Qt's StandardKey.Redo is a LIST, and it differs per platform --
    Ctrl+Y first on Windows, Ctrl+Shift+Z on macOS. `setShortcut()` binds
    only the first of them, which is why Ctrl+Shift+Z did nothing on
    Windows (issue #377).

    Both are named here rather than trusting that table: Ctrl/Cmd+Shift+Z
    is what OpenSCAD, VS Code, the Adobe tools and macOS itself use, and
    Ctrl+Y is the Office/Windows habit worth keeping. Qt maps Ctrl to
    Command on macOS, so this is Cmd+Shift+Z there without a special case.
    """
    keys = list(QKeySequence.keyBindings(QKeySequence.StandardKey.Redo))
    for extra in (QKeySequence("Ctrl+Shift+Z"), QKeySequence("Ctrl+Y")):
        if extra not in keys:
            keys.append(extra)
    return keys


def _resolve_export_format(path: str, chosen_filter: str):
    """(path, extension) for a save dialog result.

    A suffix the user typed wins over the format dropdown: typing
    "part.ply" while 3MF is selected means they want PLY, whatever the
    dropdown says. Otherwise the dropdown decides and its extension is
    appended -- which is how picking a format and typing a bare name comes
    out right, where before it silently wrote STL whatever was selected.

    An unrecognised suffix is appended to, not replaced ("part.v2" ->
    "part.v2.3mf"), because the text is the user's and may not be a suffix
    at all. Comparison is case-insensitive but the path keeps its own case,
    so "PART.STL" is STL and stays "PART.STL" -- appending ".stl" to it,
    which the old code did, produced "PART.STL.stl".
    """
    by_filter = dict(_EXPORT_FORMATS)
    known = set(by_filter.values())
    ext = Path(path).suffix.lower()
    if ext in known:
        return path, ext
    ext = by_filter.get(chosen_filter, _EXPORT_FORMATS[0][1])
    return path + ext, ext
_EXAMPLES_DIR = Path(__file__).parent.parent / "resources" / "examples"


def examples_dir() -> Path:
    """The example scripts shipped inside the application."""
    return _EXAMPLES_DIR


_examples_copy: Path | None = None


def example_resolve_path(path) -> str:
    """Where an example opened as an untitled copy should resolve relative
    paths from: the same file inside a session-scoped copy of the examples.

    `import("data/knob.stl")` resolves against the folder the parsed temp
    file sits in. An untitled tab's temp went to the system temp folder, so
    every example reading a data file failed (#883). The installed examples
    are no place for the temp either: read-only under Program Files, and
    inside a signed macOS bundle. The whole tree is ~140K, copied once.
    """
    global _examples_copy
    if _examples_copy is None or not _examples_copy.is_dir():
        import atexit, shutil
        root = Path(tempfile.mkdtemp(prefix="belfryscad-examples-"))
        shutil.copytree(examples_dir(), root / "examples")
        atexit.register(shutil.rmtree, root, True)
        _examples_copy = root / "examples"
    return str(_examples_copy / Path(path).resolve().relative_to(examples_dir().resolve()))


def example_categories() -> list[tuple[str, list[Path]]]:
    """(category, example paths) from the bundled manifest, skipping any
    file or category that is missing. Empty if the manifest is."""
    try:
        manifest = json.loads((examples_dir() / "examples.json").read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    out = []
    for category, names in manifest.items():
        paths = [p for p in (examples_dir() / category / n for n in names) if p.is_file()]
        if paths:
            out.append((category, paths))
    return out


def file_dialog_dir() -> str:
    """Where File > Open and an untitled Save As start (#690): the folder a
    .scad was last opened from or saved to, else Documents (see
    main._default_working_dir).

    Ours, not Qt's: given "", Qt falls back to its lastVisited -- one key
    shared by every Qt app -- and then to the cwd, which for a Windows
    Start-menu launch is the read-only install folder. Qt then hands that
    to IFileDialog::SetFolder, which overrides Windows' own memory too.
    Exports, include/use and import() never move it, as in OpenSCAD.
    """
    last = app_settings().value("lastFileDir", "")
    if last and os.path.isdir(last):
        return last
    from belfryscad.main import _default_working_dir
    return str(_default_working_dir() or "")


def remember_file_dir(path: str) -> None:
    app_settings().setValue("lastFileDir", os.path.dirname(os.path.abspath(path)))


def _fmt_elapsed(elapsed_ms: float) -> str:
    if elapsed_ms >= 1000:
        return f"({elapsed_ms / 1000:.3f}s)"
    return f"({elapsed_ms:.0f} ms)"


def _replace_text_keeping_scroll(editor, text: str):
    """Turn the editor's text into `text` without moving what is on screen,
    and return the changed span of the new text as (start, end).

    Only the part that differs is replaced -- the common prefix and suffix
    stay put -- in one edit, so every other block keeps its layout. The
    whole-document `setPlainText()` this replaced threw the layout away, and
    under word wrap the scroll bar counts visual LINES, not blocks: the value
    restored afterwards named a different line once the document re-laid
    out, and undo or redo moved the view by several lines (#531, still seen
    after #533 fixed the unwrapped case).

    The view is anchored on the line at its top: the same block, the same
    wrapped line within it, moved down or up by however many lines an edit
    ABOVE it added or removed, so an undo far above the view does not slide
    the text being looked at.
    """
    from PySide6.QtGui import QTextCursor
    from belfryscad.qt_positions import qt_length, to_index, to_qt
    old = editor.toPlainText()
    if old == text:
        return qt_length(text), qt_length(text)
    start = 0
    limit = min(len(old), len(text))
    while start < limit and old[start] == text[start]:
        start += 1
    tail = 0
    while tail < limit - start and old[-1 - tail] == text[-1 - tail]:
        tail += 1
    old_end, new_end = len(old) - tail, len(text) - tail
    # Python indices so far; the document wants Qt's UTF-16 positions, which
    # differ after any emoji -- one character, two positions.
    start, old_end, new_end = to_qt(old, start), to_qt(old, old_end), to_qt(text, new_end)

    vbar, hbar = editor.verticalScrollBar(), editor.horizontalScrollBar()
    top = editor.firstVisibleBlock()
    top_no = top.blockNumber()
    line_in_top = max(0, vbar.value() - top.firstLineNumber())
    h = hbar.value()
    above = old_end <= top.position()
    blocks_before = editor.document().blockCount()

    cursor = QTextCursor(editor.document())
    cursor.beginEditBlock()
    cursor.setPosition(start)
    cursor.setPosition(old_end, QTextCursor.MoveMode.KeepAnchor)
    cursor.insertText(text[to_index(text, start):to_index(text, new_end)])
    cursor.endEditBlock()

    if above:
        top_no += editor.document().blockCount() - blocks_before
    block = editor.document().findBlockByNumber(max(0, top_no))
    if block.isValid():
        vbar.setValue(min(block.firstLineNumber() + line_in_top, vbar.maximum()))
    hbar.setValue(min(h, hbar.maximum()))
    return start, new_end


def _indexed_span(span, tab):
    """`span` with its offsets as Python indices into `tab`'s text. The
    evaluator reports UTF-8 bytes, so any non-ASCII character earlier in the
    file -- an em dash in a comment -- shifted selection, gizmo edits and
    nudges right by a byte or more per character."""
    from belfryscad.qt_positions import byte_to_index
    convert = byte_to_index(tab.editor.toPlainText())
    if convert is None:
        return span
    span = copy.copy(span)
    span.start_offset, span.end_offset = convert(span.start_offset), convert(span.end_offset)
    return span


def _cursor_position(editor) -> int:
    """The editor's cursor offset, never negative.

    `setPlainText()` replaces the whole document, and a `contentsChanged`
    handler that runs across that replacement can read a cursor still
    attached to the old one -- a null cursor, whose `position()` is **-1**.
    Stored, that -1 came back on the matching redo as
    `QTextCursor::setPosition: Position '-1' out of range`, and it is also
    compared in `_TextEditCmd.mergeWith`, where a bogus value quietly stops
    a burst of edits merging.
    """
    return max(0, editor.textCursor().position())


def _place_cursor(editor, pos, changed=None) -> None:
    """Put the cursor at `pos` after an undo or redo, scrolling only when it
    has to (#531): not at all when the cursor is already on screen; just far
    enough to show it when the changed text is on screen but the cursor is
    not; centred when the change is out of view entirely, so the undone edit
    lands in the middle rather than hugging an edge (#389)."""
    cursor = editor.textCursor()
    # Clamped both ends: a stored position can be -1 as well as past the end
    # (see `_cursor_position`). Qt rejects a negative one with a console
    # warning and leaves the cursor wherever it was.
    end = editor.document().characterCount() - 1
    cursor.setPosition(max(0, min(pos, end)))
    view = editor.viewport().rect()
    visible = view.contains(editor.cursorRect(cursor))
    change_visible = False
    if changed is not None:
        c = editor.textCursor()
        c.setPosition(max(0, min(changed[0], end)))
        change_visible = view.intersects(editor.cursorRect(c))
    vbar, hbar = editor.verticalScrollBar(), editor.horizontalScrollBar()
    v, h = vbar.value(), hbar.value()
    editor.setTextCursor(cursor)
    if visible:
        vbar.setValue(v)      # setTextCursor may have nudged it; it had no need to
        hbar.setValue(h)
    elif change_visible:
        editor.ensureCursorVisible()
    else:
        editor.centerCursor()


class _TextEditCmd(QUndoCommand):
    """Undo command for raw text edits in the code editor."""
    _MERGE_WINDOW = 3.0   # seconds: edits this close are merged into one undo step

    def __init__(self, tab, editor, before, cursor_before, after, cursor_after):
        super().__init__("Edit")
        self._tab = tab
        self._editor = editor
        self._before = before
        self._cursor_before = cursor_before
        self._after = after
        self._cursor_after = cursor_after
        self._t = time.monotonic()
        self._first_redo = True   # push() calls redo() immediately; skip it

    def id(self):
        return 2000

    def mergeWith(self, other):
        # A burst of typing is one undo step, but only while it continues
        # where the last keystroke left off. An edit that starts somewhere
        # else -- the cursor was moved between keystrokes -- is its own
        # step; merged, one undo threw away both and put the cursor at the
        # FIRST edit's start, the "jumps to the previous action" of #389.
        if (not isinstance(other, _TextEditCmd)
                or other._tab is not self._tab
                or other._t - self._t > self._MERGE_WINDOW
                or other._cursor_before != self._cursor_after):
            return False
        self._after = other._after
        self._cursor_after = other._cursor_after
        self._t = other._t
        return True

    def _set_cursor(self, pos, changed=None):
        _place_cursor(self._tab.views.active, pos, changed)

    def undo(self):
        self._tab._suppress_text_undo = True
        changed = _replace_text_keeping_scroll(self._editor, self._before)
        self._tab._suppress_text_undo = False
        self._tab._last_text = self._before
        self._tab._last_cursor = self._cursor_before
        self._set_cursor(self._cursor_before, changed)

    def redo(self):
        if self._first_redo:
            self._first_redo = False
            return   # text is already correct; user just typed it
        self._tab._suppress_text_undo = True
        changed = _replace_text_keeping_scroll(self._editor, self._after)
        self._tab._suppress_text_undo = False
        self._tab._last_text = self._after
        self._tab._last_cursor = self._cursor_after
        self._set_cursor(self._cursor_after, changed)


def _shifted_offset(before: str, after: str, offset: int) -> int:
    """Where `offset` in `before` is in `after`, for an edit that changed
    one run of text: moved by the change's length if the run ends at or
    before it, otherwise left alone."""
    n = min(len(before), len(after))
    tail = 0
    while tail < n and before[-1 - tail] == after[-1 - tail]:
        tail += 1
    if len(before) - tail <= offset:
        return offset + len(after) - len(before)
    return offset


class _GizmoCmd(QUndoCommand):
    def __init__(self, tab, editor, before, after, render_fn, new_node_start, restore_fn,
                 merge_id, label, viewport):
        super().__init__(label)
        self._tab = tab
        self._viewport = viewport
        self._editor = editor
        self._before = before
        self._after = after
        self._render = render_fn
        self._new_node_start = new_node_start
        self._restore = restore_fn
        self._merge_id = merge_id

    def id(self):
        return self._merge_id

    def mergeWith(self, other):
        if (not isinstance(other, _GizmoCmd)
                or other._tab is not self._tab
                or other._merge_id != self._merge_id):
            return False
        self._after = other._after
        self._render = other._render
        self._new_node_start = other._new_node_start
        return True

    def undo(self):
        self._tab._suppress_text_undo = True
        _replace_text_keeping_scroll(self._editor, self._before)
        self._tab._suppress_text_undo = False
        self._tab._last_text = self._before
        self._render()
        # Through the viewport, so the transform buttons hide with it.
        self._viewport.set_selection(None)
        self._editor.clear_selection()
        self._viewport.update()

    def redo(self):
        self._tab._suppress_text_undo = True
        _replace_text_keeping_scroll(self._editor, self._after)
        self._tab._suppress_text_undo = False
        self._tab._last_text = self._after
        self._render()
        self._restore(self._new_node_start)


@dataclass
class _TabModel:
    """A tab's last render, and the view of it the user left."""
    bodies: list
    id_to_node: dict
    geometry: object        # C++-side handle for Export
    is_preview: bool
    csg_tree: object
    camera: dict | None = None
    bounds: tuple | None = None
    measurements: list = field(default_factory=list)


class FileTab(QWidget):
    """Per-editor-tab widget: holds only the CodeEditor and per-file metadata."""

    # Stable per-tab id handed to the AI chat pane's tools. A real counter,
    # not id(self): CPython reuses object ids after a tab is closed, so a
    # stale tool-call reference could otherwise silently hit a different
    # tab. In-memory only -- chat sessions don't outlive the app.
    _next_chat_id = 1

    def __init__(self, parent=None):
        super().__init__(parent)
        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        #: The primary view: the one whose text is saved, rendered, undone
        #: and shared with other windows. Splits (View > Split) are copies
        #: kept equal to it -- see `views` and `_mirror_from`.
        self.editor = CodeEditor()
        self.views = self.editor.views
        self._mirroring = False
        self._layout.addWidget(self.editor)
        self._watch_view(self.editor)
        self.chat_id = FileTab._next_chat_id
        FileTab._next_chat_id += 1
        self.file_path = None
        #: Customizer values set for this tab, {name: value}: applied at
        #: render and debug, never written into the source unless asked
        #: (#1146). Lost with the tab, as in OpenSCAD; presets keep them.
        self.customizer_overrides: dict = {}
        # A name for a tab that isn't on disk yet -- the AI's
        # propose_new_script supplies one, and without this the tab it
        # created read as "Untitled" and its filename argument did nothing.
        self.suggested_name = None
        # For an untitled tab, a path to resolve relative use/include/import
        # against as if the buffer were that file (an example copy, #883).
        # file_path wins once the tab is saved.
        self.resolve_near = None
        # Final $export_name from the last successful render, sanitised.
        # None until this tab has rendered once; the Export dialog then
        # falls back to the file's own basename.
        self.export_name = None
        #: What this tab last drew, as a _TabModel: shown again when the user
        #: switches back to it (#1292). None if nothing, or if dropped.
        self.model = None
        #: Whether `model` is up to date enough not to preview on a switch:
        #: tried since the file was opened or changed on disk, drawn or not.
        self.previewed = False
        self.is_modified = False
        # This tab's crash backup, once a modified buffer has been rendered
        # (MainWindow._save_backup); removed when the tab closes.
        self.backup_path = None
        self.root_scope = None
        # The temp file most recently parsed for this tab's root_scope --
        # _RenderWorker always parses a temp copy of the live buffer (see
        # its own doc comment), so AST node .position.origin values for
        # this tab's own top-level code point here, not at file_path. Kept
        # around so _go_to_definition can recognize "this tab" either way.
        self._last_parse_path = None
        self._last_text = ""
        self._last_cursor = 0
        self._suppress_text_undo = False
        #: This tab's own undo history. One stack per tab, gathered into the
        #: window's QUndoGroup -- undo in one tab used to walk back into
        #: another's edits once its own ran out (#540). A tab never moves
        #: between windows (`_tear_off_tab` opens a fresh tab in the new
        #: one), so a stack belongs to one group for life.
        self.undo_stack = QUndoStack()

    def _watch_view(self, view):
        view.document().contentsChanged.connect(lambda v=view: self._mirror_from(v))

    def _mirror_from(self, src):
        """Copy an edit in view `src` into every other view of the file.

        Each view has its own document: one shared document would fold,
        and wrap at one width, in every view at once. Only the changed span
        is replaced, so each view keeps its scroll, folds and caret. The
        primary goes last, since MainWindow._on_editor_changed fires as it
        changes and the other views must already be up to date by then.
        """
        if self._mirroring or len(self.views) < 2:
            return
        text = src.toPlainText()
        self._mirroring = True
        try:
            for v in sorted((v for v in self.views if v is not src),
                            key=lambda v: v is self.editor):
                _replace_text_keeping_scroll(v, text)
        finally:
            self._mirroring = False
        lines = (src.breakpoint_lines(), src.bookmark_lines())
        for v in self.views:
            if v is not src and (v.breakpoint_lines(), v.bookmark_lines()) != lines:
                v._breakpoint_marks.set_lines(sorted(lines[0]))
                v._bookmarks.set_lines(lines[1])
                v._line_number_area.update()
        # Highlights src re-made before the others had the edit (its Find
        # bar re-searching, say) were copied at the old text's positions.
        src._share_highlights(force=True)

    def split(self, view, orientation) -> "CodeEditor":
        """A new view of the file beside `view`, sharing its space."""
        new = CodeEditor()
        new.views = self.views
        new.setPlainText(self.editor.toPlainText())
        QPlainTextEdit.setReadOnly(new, self.editor.isReadOnly())
        new._breakpoint_marks.set_lines(sorted(self.editor.breakpoint_lines()))
        new._bookmarks.set_lines(self.editor.bookmark_lines())
        self.views.append(new)
        self._watch_view(new)
        # Room for a few lines and a readable width in every split (#506).
        fm = view.fontMetrics()
        for v in (view, new):
            v.setMinimumSize(30 * fm.horizontalAdvance("M"), 4 * fm.lineSpacing())
        parent = view.parentWidget()
        if isinstance(parent, QSplitter) and parent.orientation() == orientation:
            i = parent.indexOf(view)
            sizes = parent.sizes()
            parent.insertWidget(i + 1, new)
            sizes[i:i + 1] = [sizes[i] // 2, sizes[i] - sizes[i] // 2]
            parent.setSizes(sizes)
        else:
            splitter = QSplitter(orientation)
            splitter.setChildrenCollapsible(False)
            self._replace_child(parent, view, splitter)
            splitter.addWidget(view)
            splitter.addWidget(new)
            view.show()
            half = (view.width() if orientation == Qt.Orientation.Horizontal else view.height()) // 2
            splitter.setSizes([max(half, 1), max(half, 1)])
        new.verticalScrollBar().setValue(view.verticalScrollBar().value())
        view._share_highlights(force=True)
        return new

    def close_split(self, view) -> bool:
        """Remove a split view; the primary stays. False if it can't go."""
        if view is self.editor or view not in self.views:
            return False
        self.views.remove(view)
        if self.views.active is view:
            self.views.active = self.editor
        splitter = view.parentWidget()
        view.setParent(None)
        view.deleteLater()
        if splitter.count() == 1:
            only = splitter.widget(0)
            self._replace_child(splitter.parentWidget(), splitter, only)
            only.show()
            # Out of its parent now, not when deleteLater gets round to it,
            # or that parent still counts it as a second child.
            splitter.setParent(None)
            splitter.deleteLater()
        return True

    def _replace_child(self, parent, old, new):
        """Put `new` where `old` is, in the tab or in a splitter. Not
        QSplitter.replaceWidget: PySide deletes the widget it hands back,
        and that is a view still in use."""
        if parent is self:
            self._layout.replaceWidget(old, new)
            # Alone again: no split to keep a minimum size for.
            new.setMinimumSize(0, 0)
        else:
            sizes = parent.sizes()
            parent.insertWidget(parent.indexOf(old), new)
            parent.setSizes(sizes)

    def display_name(self):
        if self.file_path:
            import os
            name = os.path.basename(self.file_path)
        else:
            name = self.suggested_name or "Untitled"
        name += "*" if self.has_unsaved_content() else ""
        name += " (ro)" if self.editor.isReadOnly() else ""
        return name

    def tab_label(self):
        """display_name() for the tab itself. The tab bar drops `.scad`
        when the tabs don't fit (_ShrinkingTabBar, #1096); the tooltip
        keeps the full path, and dialogs keep the full name."""
        return self.display_name()

    def has_unsaved_content(self):
        """Whether this buffer holds text that is not on disk.

        Not just `is_modified`: a buffer can hold content it never got
        from a file and has not been edited since -- an example opened as
        a copy, or a script the AI proposed. Those are exactly as unsaved
        as an edited file, and showing them without the `*` claimed they
        were safe.

        A brand-new EMPTY Untitled buffer is excluded, since there is
        nothing in it to lose; it earns its `*` the moment anything is
        typed, via is_modified. document().isEmpty() rather than
        toPlainText(), which would copy the whole document every time a
        tab label is refreshed.
        """
        if self.is_modified:
            return True
        return not self.file_path and not self.editor.document().isEmpty()

    def message_label(self):
        """What to call this tab in an evaluator message.

        Every render writes the live buffer to a temp file -- saved or not,
        since the C++ parser is path-based -- so every position the
        evaluator reports names a `belfryscad-XXXX.scad` nobody recognises.
        This is what gets substituted back in.

        Not `display_name()`: that carries a bare `*` for modified, which is
        legible on a tab but cryptic mid-sentence. Spelled out here, and only
        when there IS a saved version to differ from -- an untitled buffer
        is unsaved by definition and does not need telling.
        """
        import os
        if not self.file_path:
            return self.suggested_name or "Untitled"
        base = os.path.basename(str(self.file_path))
        return f"{base} (unsaved)" if self.is_modified else base

    def tooltip_text(self):
        """Full path, for the tab's tooltip.

        A tab label is only the basename, so two files of the same name in
        different directories are indistinguishable without this. A buffer
        never saved has no path to show, and says so rather than showing
        nothing at all.
        """
        if self.file_path:
            return str(self.file_path)
        return f"{self.suggested_name or 'Untitled'} — not saved yet"


class _RenderCallback(QObject):
    """Lives in the main thread; receives cross-thread signals from _RenderWorker.

    Because this object is never moved to the worker thread, Qt auto-detects the
    thread boundary and uses QueuedConnection, routing all slots to the main thread.
    """

    def __init__(self, main_window, file_tab, render_id: int, parent=None):
        super().__init__(parent)
        self._mw = main_window
        self._file_tab = file_tab
        self._render_id = render_id
        self._repeat_blocks: dict[int, int] = {}   # repeat id -> console block
        self._landed = False                      # on_finished ran: no error

    @Slot(str)
    def on_logged(self, msg: str):
        if self._render_id == self._mw._render_id:
            self._mw._console.append_output(self._mw._relabel_paths(msg))

    @Slot(list)
    def on_logged_batch(self, msgs: list):
        if self._render_id == self._mw._render_id:
            console = self._mw._console
            for msg in msgs:
                if isinstance(msg, tuple):       # ("repeat", id, message)
                    _, pid, like = msg
                    self._repeat_blocks[pid] = console.append_repeat(self._mw._relabel_paths(like))
                else:
                    console.append_output(self._mw._relabel_paths(msg))

    @Slot(object)
    def on_repeat_counts(self, counts: dict):
        if self._render_id == self._mw._render_id:
            for pid, n in counts.items():
                if pid in self._repeat_blocks:
                    self._mw._console.set_repeat(self._repeat_blocks[pid], n)

    @Slot(str)
    def on_tmp_path(self, path: str):
        if self._render_id == self._mw._render_id:
            self._mw._register_temp_path(path, self._file_tab)

    @Slot(str)
    def on_parse_errored(self, captured: str):
        if self._render_id == self._mw._render_id:
            self._mw._console.append_output(self._mw._relabel_paths(captured.rstrip()))
            self._mw._parse_error_to_editor(self._file_tab, captured)

    @Slot(object, object, str)
    def on_ast_ready(self, nodes, root_scope, parse_path: str):
        if self._render_id == self._mw._render_id:
            self._file_tab.root_scope = root_scope
            self._file_tab._last_parse_path = parse_path
            # parse_path too: the argument hint reads a declaration back
            # off disk, and code in THIS buffer was parsed from a temp copy,
            # so it has to know which origin means "read the live text".
            self._file_tab.editor.update_user_names(root_scope, parse_path)

    @Slot(object, object, float, object, object, object, object, object)
    def on_finished(self, bodies, id_to_node, elapsed_ms: float, final_vp: dict, csg_tree: list, profile_result,
                    geometry=None, export_name=None):
        self._landed = True
        self._mw._on_render_done(self._file_tab, bodies, id_to_node, elapsed_ms, self._render_id, final_vp, csg_tree,
                                 profile_result=profile_result, geometry=geometry, export_name=export_name)

    @Slot()
    def on_done(self):
        self._mw._set_render_busy(False)
        if self._render_id == self._mw._render_id:
            if not self._landed and self._mw._animate_pane.is_playing():
                # A frame that failed stops the animation, leaving its error
                # on the console. Playing on cleared and reprinted it every
                # frame, so it flashed too fast to read (#1116).
                self._mw._animate_pane.pause()
                self._mw.log("Animation paused: the frame did not render.")
            self._mw._on_render_thread_done(self._file_tab)


class _RenderCancel(threading.Event):
    """A render's Cancel. Setting it also requests the evaluator's own
    CancelSignal, which stops a running evaluate() even when the script
    prints nothing -- the echo callback, the only other way in, never runs
    for one of those (#554)."""

    def __init__(self):
        super().__init__()
        from openscad_cpp_evaluator import CancelSignal
        self.signal = CancelSignal()

    def set(self):
        super().set()
        self.signal.request()


class _RenderWorker(QObject):
    """Runs parse + evaluate in a background thread. All signals are queued to the main thread."""
    logged = Signal(str)
    logged_batch = Signal(list)          # the script's own output, batched (#554)
    repeat_counts = Signal(object)       # {repeat id: copies not shown}, see _echo
    parse_errored = Signal(str)          # captured stdout; triggers editor error marking
    tmp_path_ready = Signal(str)         # temp .scad holding the live buffer, for label mapping
    ast_ready = Signal(object, object, str)   # (nodes, root_scope, parse_path) — emitted after successful parse
    finished = Signal(object, object, float, object, object, object, object, object)  # (bodies, id_to_node, elapsed_ms, final_vp, csg_tree, profile_result, geometry, export_name)
    done = Signal()                      # always emitted at end of run(), for thread cleanup

    def __init__(self, source: str, file_path, cancel: threading.Event, viewport_params: dict | None = None,
                 manifold_cache=None, profile: bool = False, max_warnings: int | None = None,
                 keep_minuend_color: bool = False, near=None, appended: str = ""):
        super().__init__()
        self._source = source
        self._appended = appended     # Customizer values, see overrides.py
        self._file_path = file_path
        self._near = near or file_path
        self._cancel = cancel
        self._viewport_params = viewport_params or {}
        self._manifold_cache = manifold_cache
        self._profile = profile
        self._keep_minuend_color = keep_minuend_color
        self._max_warnings = max_warnings   # stop the render at this many; None never
        self._stopped_on_warning = False    # set when that limit is what ended the render
        # Set instead when the warning that reached the limit is one about a
        # shape drawn anyway (a non-manifold polyhedron or import): the render
        # finishes so that shape is shown, with everything past the limit
        # kept off the console but counted here.
        self._finishing_past_limit = False
        self._past_limit = 0
        self._tmp_path = None  # temp .scad for an unsaved buffer; unlinked in run()
        # The script's own output (#554). One queued signal per message let a
        # warning flood swamp the UI thread -- 60,000 warnings stalled the
        # event loop for 21 s, and Windows greys a window out after 5 -- so
        # messages are sent in batches, and a render shows at most
        # _SHOWN_CAP of them, then says how many more there were.
        self._pending: list[str] = []
        self._last_flush = 0.0
        self._warnings = 0
        self._shown = 0
        self._hidden = 0
        self._hidden_warnings = 0
        # Identical messages: the first _REPEAT_SHOWN print, then one
        # "(Message repeats N more times)" line counts the rest, its N
        # updated in place as copies arrive. Keyed on the whole text, so
        # it collapses repeats that are not adjacent -- two warnings taking
        # turns inside a loop -- as well as runs.
        self._seen: dict[str, int] = {}
        self._repeat_id: dict[str, int] = {}
        self._repeat_dirty: set[str] = set()

    #: Copies of one message printed before the rest become a count.
    _REPEAT_SHOWN = 10

    #: Messages from one render the console shows before summarising the
    #: rest. Past this they are unreadable anyway, and each costs the UI
    #: thread about 0.45 ms.
    _SHOWN_CAP = 1000
    #: Longest a message waits in a batch before it is sent.
    _FLUSH_INTERVAL = 0.1

    class _Cancelled(RuntimeError):
        """Raised from inside echo_fn when the render has been cancelled:
        the only point at which a running evaluate() can be interrupted.
        Surfaces as EvalError, which the handler then keeps quiet about --
        Cancel has already said so."""

    class _HardWarning(RuntimeError):
        """Raised from inside echo_fn to stop the render at the first warning.

        Same mechanism the --hardwarnings CLI path uses: nanobind normalizes
        any exception raised inside a Python callback into the evaluator's own
        EvalError on the way out, so the existing `except EvalError` handler
        reports it with no extra plumbing.

        This genuinely short-circuits rather than just reporting afterwards.
        Measured on a script whose warning precedes ~600 spheres: 8.6s to
        render normally, 1.2s to stop at the warning -- echo_fn fires between
        the resolve pass and the expensive Manifold work, so raising there
        skips the latter entirely.
        """

    # The evaluator's words for a mesh it keeps and draws although it is not a
    # valid solid (polyhedron, import): stopping there would hide the very
    # shape the warning is about (#566).
    _DRAWN_ANYWAY = "drawing the object as"

    def _echo(self, msg: str):
        import time
        if self._cancel.is_set():
            raise _RenderWorker._Cancelled()
        if overrides.is_override_warning(msg):
            return      # a Customizer value overriding its own default
        if self._finishing_past_limit:
            # Past the limit: the render only runs on to draw the shape.
            if msg.startswith("ERROR"):
                self._pending.append(msg)
            else:
                self._past_limit += 1
            return
        warning = msg.startswith("WARNING:")
        self._warnings += warning
        seen = self._seen[msg] = self._seen.get(msg, 0) + 1
        if seen > self._REPEAT_SHOWN:
            # Past the first few copies: counted, not printed, and not
            # against _SHOWN_CAP, which is for messages worth reading.
            if msg not in self._repeat_id:
                self._repeat_id[msg] = len(self._repeat_id)
                self._pending.append(("repeat", self._repeat_id[msg], msg))
            self._repeat_dirty.add(msg)
        # An ERROR always gets through: it is the line that says what failed.
        elif self._shown < self._SHOWN_CAP or msg.startswith("ERROR"):
            self._shown += 1
            self._pending.append(msg)
        else:
            self._hidden += 1
            self._hidden_warnings += warning
        stop = warning and self._max_warnings and self._warnings >= self._max_warnings
        if stop or time.monotonic() - self._last_flush >= self._FLUSH_INTERVAL:
            self._flush()
        if stop and self._DRAWN_ANYWAY in msg:
            self._finishing_past_limit = True
            return
        if stop:
            # The warning that tripped the limit reached the console above:
            # the point of stopping is to look at it.
            self._stopped_on_warning = True
            raise _RenderWorker._HardWarning(
                msg if self._max_warnings == 1 else
                f"Render stopped after {self._warnings} warnings "
                f"(Preferences > Render > Stop rendering after).")

    def _flush(self):
        import time
        if self._pending:
            self.logged_batch.emit(self._pending)
            self._pending = []
        if self._repeat_dirty:
            self.repeat_counts.emit({self._repeat_id[m]: self._seen[m] - self._REPEAT_SHOWN
                                     for m in self._repeat_dirty})
            self._repeat_dirty = set()
        self._last_flush = time.monotonic()

    def _log(self, text: str):
        """A worker message, after everything the script said before it."""
        self._end_output()
        self.logged.emit(text)

    def _end_output(self):
        self._flush()
        if self._hidden:
            n, w = self._hidden, self._hidden_warnings
            self._hidden = self._hidden_warnings = 0
            self.logged.emit(
                f"... {n:,} more message{'' if n == 1 else 's'} not shown"
                + (f" ({w:,} warning{'' if w == 1 else 's'})" if w else "")
                + f": the console shows the first {self._SHOWN_CAP:,} of a render.")

    @Slot()
    def run(self):
        try:
            self._do_render()
        finally:
            if not self._cancel.is_set():
                self._end_output()
            # The C++ evaluator reads the file at eval time, so the temp
            # file _do_render always writes the live buffer to must outlive
            # it -- clean it up here.
            scad_temp.remove(self._tmp_path)
            self._tmp_path = None
            self.done.emit()

    def _do_render(self):
        import time as _time, traceback
        from openscad_cpp_evaluator import Evaluator, EvalError, ParseError, parse as _oce_parse, to_renderable_bodies

        _t0 = _time.perf_counter()

        # Always render *self._source* (the live editor buffer captured by
        # _render() at trigger time), never self._file_path's on-disk
        # content directly -- F6/Render must reflect unsaved edits, not
        # just whatever was last saved. A temp .scad is written either way
        # (the C++ parser/evaluator are both path-based) and unlinked in
        # run()'s finally. When the tab has a real file_path, the temp file
        # goes in *that* file's own directory so relative use/include
        # statements still resolve (same convention as
        # belfryscad.headless's CLI -D handling, _prepare_source).
        parse_path = self._tmp_path = overrides.write_temp(
            self._source, self._appended, near=self._near)
        # Every position the evaluator reports (errors, warnings, profile
        # call sites) names this temp file rather than the tab, since that
        # is genuinely what it parsed. Announce it so the UI can show the
        # tab's name instead of a tmpXXXX.scad nobody recognises.
        self.tmp_path_ready.emit(parse_path)

        # --- Parse (C++) ---
        try:
            root_scope = _oce_parse(parse_path)
        except ParseError as e:
            self.parse_errored.emit(str(e))
            return
        except Exception as e:
            self._log(f"Parse error: {e}")
            return

        self.ast_ready.emit(None, root_scope, parse_path)

        if self._cancel.is_set():
            return

        # --- Evaluate ---
        # A thin slab for 2D shapes, so they read as flat contours here;
        # export (`evaluator.geometry`) keeps OpenSCAD's 1 unit regardless.
        evaluator = Evaluator(echo_fn=self._echo, manifold_cache=self._manifold_cache, profile=self._profile,
                              keep_minuend_color=self._keep_minuend_color,
                              flat_preview_height=FLAT_PREVIEW_HEIGHT,
                              cancel_signal=getattr(self._cancel, "signal", None))
        try:
            # Seeded from the ORIGINAL path, not parse_path -- an unsaved
            # buffer renders through a temp file whose name would otherwise
            # leak into the export dialog.
            params = seed_params(self._viewport_params, self._file_path)
            bodies, id_to_node = evaluator.evaluate(parse_path, params)
            # The same geometry, still on the C++ side. Export needs real
            # Manifolds, not the flattened arrays the renderer gets, so the
            # handle rides along rather than being rebuilt at save time.
            geometry = evaluator.geometry
        except RecursionError:
            elapsed_ms = (_time.perf_counter() - _t0) * 1000
            self._log(f"Error: AST too deeply nested (recursion limit exceeded during evaluation).  {_fmt_elapsed(elapsed_ms)}")
            return
        except EvalError as e:
            if self._cancel.is_set():
                return          # Cancel has already said so
            elapsed_ms = (_time.perf_counter() - _t0) * 1000
            if self._stopped_on_warning:
                # The warning itself is already on the console; repeating it
                # under "Eval error" read as the script failing, and said
                # nothing about why nothing was drawn (#566).
                n = self._max_warnings
                self._log(f"Render stopped at {'the first warning' if n == 1 else f'{n} warnings'}, "
                          "as set in Preferences > Render > Stop rendering after; nothing was drawn. "
                          f"Set it to Never to render past warnings.  {_fmt_elapsed(elapsed_ms)}")
                return
            self._log(f"Eval error:  {_fmt_elapsed(elapsed_ms)}\n{e}")
            return
        except Exception as e:
            elapsed_ms = (_time.perf_counter() - _t0) * 1000
            self._log(f"Runtime error:  {_fmt_elapsed(elapsed_ms)}\n{e}\n{traceback.format_exc()}")
            return

        if self._cancel.is_set():
            return

        elapsed_ms = (_time.perf_counter() - _t0) * 1000

        if not bodies:
            # Delivered anyway, empty: returning here left the last render's
            # shape on screen, as if this script had drawn it.
            self._log(f"Render: no geometry produced.  {_fmt_elapsed(elapsed_ms)}")

        bodies = to_renderable_bodies(bodies)
        final_vp = {}
        for k in ("$vpt", "$vpr", "$vpd", "$vpf"):
            # Only apply values the script itself assigned -- dyn also
            # carries $vp* pre-seeded from the *current* camera (see
            # _viewport_params/viewport_params), which would otherwise
            # get reapplied as a no-op-that-isn't: if the user manually
            # orbits/pans/zooms while this render is in flight, that
            # seeded value is stale by the time it comes back here.
            if k in evaluator.dyn_explicit:
                v = evaluator.dyn[k]
                final_vp[k] = v.tolist() if hasattr(v, "tolist") else v
        # Read back unconditionally, unlike $vp* above: the seeded value IS
        # the wanted default when the script leaves it alone, and it cannot
        # go stale the way a camera value can.
        export_name = resolve_export_name(evaluator.dyn.get("$export_name"), self._file_path)
        self._end_output()
        if self._finishing_past_limit:
            n = self._max_warnings
            rest = self._past_limit
            self.logged.emit(
                f"Reached {'the first warning' if n == 1 else f'{n} warnings'} "
                "(Preferences > Render > Stop rendering after) at a shape that is drawn "
                "anyway, so the render ran on to show it"
                + (f"; {rest:,} later message{'' if rest == 1 else 's'} not shown." if rest else "."))
        self.finished.emit(bodies, id_to_node, elapsed_ms, final_vp, evaluator.csg_tree, evaluator.profile_result,
                            geometry, export_name)


def _strip_scad(label: str) -> str:
    """A tab label without its `.scad`, keeping any `*` or ` (ro)` after it."""
    return re.sub(r"\.scad(?=\*?( \(ro\))?$)", "", label, flags=re.IGNORECASE)


class _ShrinkingTabBar(QTabBar):
    """Document tabs that fit (#1096). First every `.scad` is dropped, if
    the full names don't fit. Then the longest shrink first: a tab wider
    than the rest is cut to the width of the next widest, and so on down,
    so a short name stays whole until every tab is the same width. No tab
    goes below MIN_CHARS characters of its name; past that the scroll
    arrows take over. Names are cut in the middle, where the end that tells
    similar files apart survives. Each tab's full label is its tabData."""

    MIN_CHARS = 8

    def __init__(self):
        super().__init__()
        self._relabelling = False
        self.setUsesScrollButtons(True)
        self.setElideMode(Qt.TextElideMode.ElideMiddle)
        self.setExpanding(False)
        # Fill the toolbar, so the room there is is the room to share out.
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)

    def _floor(self, index, natural):
        """The narrowest this tab may go: MIN_CHARS of its name, or its whole
        name if that is shorter -- a short name is never widened to it."""
        fm = self.fontMetrics()
        text = self.tabText(index)
        half = self.MIN_CHARS // 2
        if len(text) <= self.MIN_CHARS + 1:
            return natural          # cutting it would save next to nothing
        short = text[:half] + "\u2026" + text[-half:]
        return min(natural, natural - fm.horizontalAdvance(text) + fm.horizontalAdvance(short))

    def minimumTabSizeHint(self, index):
        # Qt shrinks tabs no further than this before it scrolls instead.
        # Overridden whole: Qt's own asks tabSizeHint about a shortened name.
        hint = super().tabSizeHint(index)
        hint.setWidth(self._floor(index, hint.width()))
        return hint

    def tabSizeHint(self, index):
        # ponytail: recomputes every tab per call, O(n^2) per layout --
        # nothing for the tab counts anyone has open.
        hint = super().tabSizeHint(index)
        widths = [super(_ShrinkingTabBar, self).tabSizeHint(i).width() for i in range(self.count())]
        cap = _water_level(widths, self.width())
        if cap is not None and hint.width() > cap:
            hint.setWidth(max(int(cap), self._floor(index, hint.width())))
        return hint

    def resizeEvent(self, event):
        super().resizeEvent(event)
        self._relabel()
        self.updateGeometry()       # the widths above depend on this one

    def setTabText(self, index, text):
        self.setTabData(index, text)
        super().setTabText(index, text)
        self._relabel()

    def tabInserted(self, index):
        super().tabInserted(index)
        self.setTabData(index, self.tabText(index))
        self._relabel()

    def tabRemoved(self, index):
        super().tabRemoved(index)
        self._relabel()

    def _relabel(self):
        """Full names if they all fit, else every tab without `.scad`."""
        if self._relabelling:
            return
        self._relabelling = True
        try:
            fm = self.fontMetrics()
            full = [self.tabData(i) or self.tabText(i) for i in range(self.count())]
            natural = sum(QTabBar.tabSizeHint(self, i).width() - fm.horizontalAdvance(self.tabText(i))
                          + fm.horizontalAdvance(f) for i, f in enumerate(full))
            fits = natural <= self.width()
            for i, f in enumerate(full):
                text = f if fits else _strip_scad(f)
                if self.tabText(i) != text:
                    QTabBar.setTabText(self, i, text)
        finally:
            self._relabelling = False


def _water_level(widths, room):
    """The width W at which capping every width at W makes them fit `room`
    -- the widest cut first -- or None when they already fit."""
    if sum(widths) <= room or not widths:
        return None
    rest = sorted(widths)
    for n, w in enumerate(rest):
        # Below w, everything from here on is capped at the same level.
        level = (room - sum(rest[:n])) / (len(rest) - n)
        if level <= w:
            return max(level, 0)
    return None


class _DetachedTabBar(QWidget):
    """A `QTabWidget`-compatible facade whose `QTabBar` (`self.tab_bar`) is a
    free-standing widget the caller places wherever it likes — e.g. in a
    toolbar spanning the full window width, rather than confined to
    whatever dock happens to contain the tab pages — while the pages
    themselves live in a `QStackedWidget` that *is* this widget's own
    layout (so `self` can drop into a dock exactly where a plain
    `QTabWidget` used to). Implements only the subset of `QTabWidget`'s
    API `MainWindow` actually uses, so no call site needs to change."""

    currentChanged = Signal(int)
    tabCloseRequested = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.tab_bar = _ShrinkingTabBar()
        self.tab_bar.setStyleSheet(document_tab_style())
        on_appearance_change(self.tab_bar,
                             lambda: self.tab_bar.setStyleSheet(document_tab_style()))
        self._stack = QStackedWidget()
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self._stack)

        self.tab_bar.currentChanged.connect(self._on_bar_current_changed)
        self.tab_bar.tabCloseRequested.connect(self.tabCloseRequested)
        self.tab_bar.tabMoved.connect(self._on_tab_moved)

    def _on_bar_current_changed(self, index: int):
        self._stack.setCurrentIndex(index)
        self.currentChanged.emit(index)

    def _on_tab_moved(self, from_index: int, to_index: int):
        widget = self._stack.widget(from_index)
        self._stack.removeWidget(widget)
        self._stack.insertWidget(to_index, widget)

    def addTab(self, widget: QWidget, label: str) -> int:
        stack_index = self._stack.addWidget(widget)
        bar_index = self.tab_bar.addTab(label)
        assert stack_index == bar_index, "tab_bar and stack indices diverged"
        return bar_index

    def removeTab(self, index: int):
        widget = self._stack.widget(index)
        if widget is not None:
            self._stack.removeWidget(widget)
        self.tab_bar.removeTab(index)

    def widget(self, index: int) -> QWidget | None:
        return self._stack.widget(index)

    def count(self) -> int:
        return self._stack.count()

    def currentIndex(self) -> int:
        return self._stack.currentIndex()

    def setCurrentIndex(self, index: int):
        self.tab_bar.setCurrentIndex(index)
        # QTabBar doesn't emit currentChanged when the index is unchanged,
        # but the stack still needs to reflect it the first time a page is
        # added at the already-current index.
        self._stack.setCurrentIndex(index)

    def currentWidget(self) -> QWidget | None:
        return self._stack.currentWidget()

    def setCurrentWidget(self, widget: QWidget):
        self.setCurrentIndex(self._stack.indexOf(widget))

    def indexOf(self, widget: QWidget) -> int:
        return self._stack.indexOf(widget)

    def setTabText(self, index: int, text: str):
        self.tab_bar.setTabText(index, text)

    def setTabToolTip(self, index: int, text: str):
        self.tab_bar.setTabToolTip(index, text)

    def setTabsClosable(self, closable: bool):
        self.tab_bar.setTabsClosable(closable)

    def setMovable(self, movable: bool):
        self.tab_bar.setMovable(movable)

    def setDocumentMode(self, doc_mode: bool):
        self.tab_bar.setDocumentMode(doc_mode)

    def setTabPosition(self, position):
        pass  # the tab bar always renders in its own strip; only "North" is ever requested

    def tabBar(self) -> QTabBar:
        return self.tab_bar


# Send to Slicer asks the 3MF questions once per launch (#1142).
_asked_3mf_this_launch = False

def _external_ai_context():
    """GUI thread: the context for an external MCP client's call, from the
    active BelfrySCAD window, or any open one when a dialog or another app
    has the focus."""
    from PySide6.QtWidgets import QApplication
    for w in [QApplication.activeWindow(), *QApplication.topLevelWidgets()]:
        if isinstance(w, MainWindow) and w.isVisible():
            return w._external_ai_context()
    return None


class MainWindow(QMainWindow):
    # Increment whenever the dock layout structure changes so stale saved
    # states are discarded rather than applied on top of the new layout.
    _LAYOUT_VERSION = 5

    # Debounce interval for Customizer-triggered auto-render -- see
    # _on_customizer_source_changed.
    _CUSTOMIZER_RENDER_DELAY_MS = 2000

    def __init__(self):
        super().__init__()
        self._migrate_stop_on_first_warning()
        self.setWindowTitle("BelfrySCAD")
        self.resize(1400, 900)

        self.setAcceptDrops(True)
        self._undo_group = QUndoGroup(self)
        self._render_cancel: threading.Event | None = None
        self._render_id: int = 0
        #: The render whose result should be framed -- see _render(reframe=).
        self._reframe_render_id: int = -1
        #: Whether the render started last is a Preview (`_render(preview=)`),
        #: and whether the geometry on screen came from one.
        self._render_is_preview: bool = True
        self._geometry = None
        self._geometry_is_preview: bool = True
        #: (render id, callable) to run once that render lands -- _render_then.
        self._after_render = None
        #: The tabs holding a `model`, latest drawn or shown last.
        self._model_tabs: list = []
        #: The render a tab switch started: one that draws nothing leaves
        #: the screen alone (a library has no model to show).
        self._switch_render_id: int = -1
        #: The tab switched to during a render, to show once that lands.
        self._show_when_done = None
        self._demo_player = None
        self._demo_recorder = None
        self._render_jobs: list = []  # (worker, callback, thread) kept alive until thread.finished
        # Window-level render results (shared by viewport, export, gizmo, selection)
        self.id_to_node: dict = {}
        # Which frame of the picked body's call chain is selected, and the
        # id it belongs to. None means "the default level for this pick" --
        # the last frame in the rendered script. Reset whenever the pick
        # changes, so stepping into BOSL2 never carries over to the next
        # thing clicked.
        self._selection_level = None
        self._selection_level_id = None
        # Offset a pending gizmo/nudge edit wants re-selected once its
        # render lands. See _restore_selection_after_gizmo.
        self._pending_reselect = None
        # Debounced render for armed value nudging; see _on_value_nudged.
        self._value_nudge_tab = None
        self._value_nudge_timer = QTimer(self)
        self._value_nudge_timer.setSingleShot(True)
        self._value_nudge_timer.timeout.connect(
            lambda: self._render(self._value_nudge_tab)
            if self._value_nudge_tab is not None else None)
        self._bodies = None
        self._last_csg_tree: list | None = None  # resolved+generated CSGNode tree from the last successful render, for "Dump CSG Tree to Console"
        self._last_profile_result = None  # ProfileResult from the last "Render with Profiling" run, for "Show Profile Report…"
        self._coverage = None  # CoverageReport from the last coverage render or test run; session-only
        # Maps a path the evaluator reports back to a friendlier label --
        # currently the temp .scad each render writes the live buffer to,
        # shown as its tab's name. Keyed by path, so stale entries from
        # earlier renders are harmless (those files no longer exist).
        self._path_labels: dict[str, str] = {}
        from openscad_cpp_evaluator import ManifoldCache
        # Content-hash cache of generated CSGNode subtrees, shared across
        # renders and debug sessions. Bounded to what the last 4 renders
        # used: an animation makes new keys every frame, and unbounded it
        # grew until a long one took all of RAM (#1117).
        self._csg_cache = ManifoldCache(keep_renders=4)
        self._rendered_tab: FileTab | None = None  # tab that produced the current viewport geometry
        self._dump_dir: Optional[str] = None
        # The step the next dumped PNG is of; None until a dump's own frame
        # is asked for, so a render already in flight when a dump starts
        # (#938) is not saved as one of its frames.
        self._dump_frame: Optional[int] = None
        self._first_show = True
        # Testing-only escape hatch: set True to make _confirm_unsaved()
        # treat every tab as if it had no unsaved changes, so a script
        # constructing a MainWindow directly can close tabs/the window
        # without blocking on the "Save changes?" QMessageBox modal (which
        # can't be driven programmatically the way a real user would).
        self.skip_unsaved_prompts = False
        # Testing-only escape hatch, like skip_unsaved_prompts above. A
        # verifier that builds a MainWindow, opens the debugger dock, raises
        # the AI dock and then closes would otherwise save that transient
        # arrangement over the user's real layout -- which is exactly how a
        # stray dock tab ends up in their window. Redirecting QSettings
        # cannot do this job: on macOS the (organization, application)
        # constructor ignores setDefaultFormat and resolves to the native
        # plist regardless.
        self.persist_settings = True

        # Measurements taken in the viewport. Deliberately in memory only
        # and cleared by a render: they are anchored to world points, and a
        # point snapped to a vertex the new geometry no longer has would
        # still draw a confident, wrong number.
        self._measurements: list = []

        # Automatic Reload and Render: watch the open files on disk and pick
        # up changes made outside the app. Paths are collected and debounced
        # rather than reloaded per signal -- a save is rarely one write, and
        # several editors do it as write-temp-then-rename, which fires more
        # than once.
        from PySide6.QtCore import QFileSystemWatcher
        self._file_watcher = QFileSystemWatcher(self)
        self._file_watcher.fileChanged.connect(self._on_watched_file_changed)
        self._file_watcher.directoryChanged.connect(self._on_watched_dir_changed)
        self._pending_reloads: set = set()
        # tab path -> (hash of the text scanned, the files it uses/includes/
        # imports), and watched dependency -> the tab paths that reach it.
        # Scanning BOSL2's std.scad takes ~75 ms, and the watch is refreshed
        # after every render, so a tab is rescanned only when its text or a
        # dependency changes.
        self._dep_cache: dict[str, tuple[int, list[str]]] = {}
        self._dep_owners: dict[str, set[str]] = {}
        # Dependencies are POLLED, as OpenSCAD polls them: (mtime, size) per
        # file every 200 ms. A file watcher drops a file deleted and
        # recreated -- the save style of several editors -- and its Windows
        # behaviour could not be verified (#770); a stat works everywhere.
        # None stamps a missing file, so its reappearance counts as a change.
        self._dep_stamps: dict[str, tuple[int, int] | None] = {}
        self._dep_poll_timer = QTimer(self)
        self._dep_poll_timer.setInterval(200)
        self._dep_poll_timer.timeout.connect(self._poll_dependencies)
        self._reload_timer = QTimer(self)
        self._reload_timer.setSingleShot(True)
        self._reload_timer.timeout.connect(self._service_pending_reloads)
        # A change asked about while the app is in the background waits for
        # it to come forward, as Notepad++ asks (#1094).
        self._deferred_reloads: set[str] = set()
        QApplication.instance().applicationStateChanged.connect(self._on_app_state_for_reloads)
        self._create_measure_actions()
        self._setup_ui()
        self._setup_menus()
        self._setup_shortcuts()
        self._new_document()
        self._restore_settings()
        self._update_measure_actions_enabled()

    def _create_measure_actions(self):
        """The measurement toggles, made before the toolbar is built.

        One QAction each, shown in both the toolbar and the Design menu, so
        the two views of the same state cannot drift apart. The group's
        ExclusiveOptional policy is what gives "only one at a time, and
        clicking the active one turns it off" -- a plain exclusive group
        would leave no way to put the tool down.
        """
        from PySide6.QtGui import QActionGroup

        def make(name, icon, tip):
            act = QAction(name, self)
            apply_themed_icon(act, _ICONS_DIR / icon)
            act.setCheckable(True)
            act.setToolTip(tip)
            return act

        self._act_measure_distance = make(
            "&Distance Between Two Points", "toolbar-measure-linear.svg",
            "Measure distance between two points")
        self._act_measure_angle = make(
            "&Angle Between Three Points", "toolbar-measure-angle.svg",
            "Measure angle between three points")
        # #1131: selects whole edges and faces, not just points on them.
        self._act_measure_features = make(
            "&Edges and Faces", "toolbar-measure-features.svg",
            "Measure between points, edges and faces")

        self._measure_group = QActionGroup(self)
        self._measure_group.setExclusionPolicy(
            QActionGroup.ExclusionPolicy.ExclusiveOptional)
        for act in (self._act_measure_distance, self._act_measure_angle,
                    self._act_measure_features):
            self._measure_group.addAction(act)
            # One handler reading the group, rather than each action acting
            # on its own toggle: switching tools fires an un-check and a
            # check, and Qt does not promise which lands first.
            act.toggled.connect(self._on_measure_action)

    def _stack_for(self, tab) -> QUndoStack:
        """The undo stack a command about `tab` belongs on."""
        return tab.undo_stack

    def _adopt_undo_stack(self, tab):
        """Put a new tab's undo stack under this window's Undo/Redo actions.

        `addStack` does not make a stack active, and `_tab_changed` is what
        normally does -- but the very first tab of a window may be added
        before anything is listening, so an empty group adopts its first
        stack as the active one.
        """
        self._undo_group.addStack(tab.undo_stack)
        if self._undo_group.activeStack() is None:
            tab.undo_stack.setActive(True)

    # ------------------------------------------------------------------
    # UI assembly
    # ------------------------------------------------------------------

    def _setup_ui(self):
        # Three toolbars, each hidden on its own (OpenSCAD has the first
        # two): file/edit/run actions, the camera views, then the viewport
        # modes and tools. They share the top row.
        self._toolbar, self._view_toolbar, self._tools_toolbar = self._make_toolbars()
        self.addToolBar(self._toolbar)
        self.addToolBar(self._view_toolbar)
        self.addToolBar(self._tools_toolbar)

        # Tab bar strip: a full-width row directly under the toolbar, holding
        # only the editor tab bar. A dedicated QToolBar is used (rather than
        # putting the tab bar inside the Editor dock, as a plain QTabWidget
        # would) because the toolbar area always spans the full window width
        # above the dock/central-widget area, whereas the Editor dock is only
        # as wide as its own dock area — cramped once many tabs are open.
        self._tab_bar_toolbar = QToolBar("Tab Bar")
        self._tab_bar_toolbar.setObjectName("TabBarToolBar")
        # Movable, but only along the top or bottom edge: a QTabBar laid in
        # a vertical toolbar stays horizontal and turns into a sliver, and a
        # floating one is a tab strip detached from the pages it switches.
        self._tab_bar_toolbar.setMovable(True)
        self._tab_bar_toolbar.setFloatable(False)
        self._tab_bar_toolbar.setAllowedAreas(
            Qt.ToolBarArea.TopToolBarArea | Qt.ToolBarArea.BottomToolBarArea)
        self._tab_bar_toolbar.setContentsMargins(0, 0, 0, 0)
        self.addToolBarBreak(Qt.ToolBarArea.TopToolBarArea)
        self.addToolBar(Qt.ToolBarArea.TopToolBarArea, self._tab_bar_toolbar)

        # Viewport is the central widget
        self._viewport = Viewport(orientation_cube=True)
        # Smaller than Viewport's own 400x300 floor, which is sized for the
        # data-viewer dialogs that also use it. The main window's viewport
        # shares a splitter with the editor and the docked panes, so its
        # minimum is what stops the window being made small; 320x200 lets it
        # go down to the smallest size a rendered image is ever wanted at.
        self._viewport.setMinimumSize(320, 200)
        self._viewport.typing_target = self._current_editor   # #841
        self._viewport.selection_changed.connect(self._on_selection_changed)
        self._viewport.selection_level_step.connect(self._step_selection_level)
        self._viewport.context_menu_requested.connect(self._viewport_context_menu)
        self._viewport.measurement_taken.connect(self._on_measurement_taken)
        self._viewport.measure_progress.connect(self._on_measure_progress)
        self._viewport.measure_log.connect(self.log)
        self._viewport.measurement_dismissed.connect(self._on_measurement_dismissed)
        self._viewport.translate_committed.connect(self._on_translate_committed)
        self._viewport.rotate_committed.connect(self._on_rotate_committed)
        self._viewport.scale_committed.connect(self._on_scale_committed)
        self._viewport.extrude_committed.connect(self._on_extrude_committed)
        self._viewport.camera_changed.connect(self._update_camera_label)
        self._viewport.size_changed.connect(self._update_size_label)
        # The busy overlay's close box; Escape does the same thing (#530).
        self._viewport.busy_cancel_requested.connect(self._cancel_busy)
        self._viewport.perspective_toggled.connect(self._on_viewport_perspective_toggled)
        self.setCentralWidget(self._viewport)

        # Corner ownership and nesting must be set before any addDockWidget calls
        # so Qt builds the splitter tree with the correct structure from the start.
        self.setCorner(Qt.Corner.TopLeftCorner, Qt.DockWidgetArea.LeftDockWidgetArea)
        self.setCorner(Qt.Corner.BottomLeftCorner, Qt.DockWidgetArea.LeftDockWidgetArea)
        self.setCorner(Qt.Corner.TopRightCorner, Qt.DockWidgetArea.RightDockWidgetArea)
        self.setCorner(Qt.Corner.BottomRightCorner, Qt.DockWidgetArea.RightDockWidgetArea)
        self.setDockNestingEnabled(True)
        # Pane separators are 1 px in some styles (macOS, some Linux themes), too thin to find (#868).
        self.setStyleSheet("QMainWindow::separator { width: 6px; height: 6px; }")
        self.setAnimated(False)  # Qt bug: dock drag-to-tab animation crashes via null QVariantAnimation

        # --- Editor dock (left) — added first so left area owns the splitter root ---
        self._tabs = _DetachedTabBar()
        self._tabs.setDocumentMode(True)
        self._tabs.setTabsClosable(True)
        self._tabs.setMovable(True)
        self._tabs.tabCloseRequested.connect(self._close_tab)
        self._tabs.currentChanged.connect(self._tab_changed)
        # A click, not currentChanged: the debugger, the AI and Go to
        # Definition bring tabs forward too, and must not swap the model.
        # Later, since the click is reported before the tab changes.
        self._tabs.tab_bar.tabBarClicked.connect(
            lambda _i: QTimer.singleShot(0, self._show_current_model))
        self._tab_bar_toolbar.addWidget(self._tabs.tab_bar)

        self._editor_dock = QDockWidget("Editor", self)
        self._editor_dock.setObjectName("EditorDock")
        self._editor_dock.setWidget(self._tabs)
        self._editor_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.addDockWidget(Qt.DockWidgetArea.LeftDockWidgetArea, self._editor_dock)

        # --- Debugger dock (right, top) — added before bottom docks ---
        self._debugger_pane = DebuggerPane()
        self._debug_session: DebugSession | None = None
        self._debug_tab: FileTab | None = None
        self._debugger_dock = QDockWidget("Debugger", self)
        self._debugger_dock.setObjectName("DebuggerDock")
        self._debugger_dock.setWidget(self._debugger_pane)
        self._debugger_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self._debugger_dock)
        self._debugger_dock.dockLocationChanged.connect(self._on_debugger_dock_location_changed)
        self._debugger_dock.topLevelChanged.connect(self._on_debugger_top_level_changed)
        self._debugger_pane.continue_requested.connect(self._on_debug_continue)
        self._debugger_pane.pause_requested.connect(self._on_debug_pause)
        self._debugger_pane.step_into_requested.connect(self._on_debug_step_into)
        self._debugger_pane.step_over_requested.connect(self._on_debug_step_over)
        self._debugger_pane.step_to_child_requested.connect(self._on_debug_step_to_child)
        self._debugger_pane.step_out_requested.connect(self._on_debug_step_out)
        self._debugger_pane.restart_requested.connect(self._on_debug_restart)
        self._debugger_pane.stop_requested.connect(self._on_debug_stop)
        self._debugger_pane.print_to_console.connect(self._on_debug_print)
        self._debugger_pane.print_value_to_console.connect(self._on_debug_print_value)
        self._debugger_pane.frame_selected.connect(self._on_debug_frame_selected)
        self._debugger_pane.set_splitter_orientation(self._current_debugger_splitter_orientation())

        # DEBUG_SHORTCUTS, not a second list: the buttons' tooltips are
        # written from the same dict, and when this was spelled out here too
        # the two drifted apart (#448).
        self._debug_shortcuts = []
        for name, btn in (
            ("continue", self._debugger_pane._btn_continue),
            ("step_over", self._debugger_pane._btn_step_over),
            ("step_into", self._debugger_pane._btn_step_into),
            ("step_to_child", self._debugger_pane._btn_step_to_child),
            ("step_out", self._debugger_pane._btn_step_out),
            ("restart", self._debugger_pane._btn_restart),
            ("stop", self._debugger_pane._btn_stop),
        ):
            sc = QShortcut(QKeySequence(DEBUG_SHORTCUTS[name]), self)
            sc.setContext(Qt.ShortcutContext.WindowShortcut)
            sc.activated.connect(btn.click)
            self._debug_shortcuts.append((name, sc))

        # --- Customizer dock (right, bottom — tabbed with Animate) ---
        self._customizer_pane = CustomizerPane()
        self._customizer_pane.source_changed.connect(self._on_customizer_source_changed)
        self._customizer_pane.overrides_changed.connect(self._on_customizer_values_changed)
        # Auto-render _CUSTOMIZER_RENDER_DELAY_MS after the user stops
        # editing Customizer fields -- start()ing an already-running QTimer
        # restarts its countdown, which
        # is exactly the debounce this needs (each new edit pushes the
        # render back out, so it only fires once editing has genuinely
        # stopped). _customizer_render_tab is the tab active when the timer
        # was (re)started, checked again on fire in case the user has since
        # switched tabs -- rendering whatever's merely current then would
        # render the wrong file.
        self._customizer_render_timer = QTimer(self)
        self._customizer_render_timer.setSingleShot(True)
        self._customizer_render_timer.timeout.connect(self._on_customizer_render_timer)
        self._customizer_render_tab = None

        self._customizer_dock = QDockWidget("Customizer", self)
        self._customizer_dock.setObjectName("CustomizerDock")
        self._customizer_dock.setWidget(self._customizer_pane)
        self._customizer_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.addDockWidget(Qt.DockWidgetArea.RightDockWidgetArea, self._customizer_dock)
        self.splitDockWidget(self._debugger_dock, self._customizer_dock, Qt.Orientation.Vertical)
        self._customizer_dock.hide()

        # --- Animate dock (right, bottom — tabbed with Customizer) ---
        self._animate_pane = AnimatePane()
        self._animate_pane.render_busy_check = lambda: bool(self._render_jobs)
        self._animate_pane.frame_changed.connect(self._on_animate_frame)
        # Direct: the folder must be known before play() renders frame 0 (#922).
        self._animate_pane.dump_started.connect(self._on_dump_started)
        self._animate_pane.dump_finished.connect(self._on_dump_finished)

        self._animate_dock = QDockWidget("Animate", self)
        self._animate_dock.setObjectName("AnimateDock")
        self._animate_dock.setWidget(self._animate_pane)
        self._animate_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.tabifyDockWidget(self._customizer_dock, self._animate_dock)
        self._animate_dock.hide()

        # --- AI Chat dock (right, bottom — tabbed with Customizer/Animate) ---
        self._ai_chat_pane = AIChatPane()
        self._ai_chat_pane.send_requested.connect(self._on_ai_send)
        self._ai_chat_pane.proposal_accepted.connect(self._on_ai_proposal_accepted)

        self._ai_chat_dock = QDockWidget("AI Chat", self)
        self._ai_chat_dock.setObjectName("AIChatDock")
        self._ai_chat_dock.setWidget(self._ai_chat_pane)
        self._ai_chat_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.tabifyDockWidget(self._customizer_dock, self._ai_chat_dock)
        self._ai_chat_dock.hide()

        # --- Testing dock (right, bottom — tabbed with the rest) ---
        # A pane rather than a dialog: a suite takes as long as it takes, and
        # the editor, console and coverage overlay all have to stay usable
        # while it runs.
        self._testing_pane = TestingPane()
        self._testing_pane.run_requested.connect(self._run_tests)
        self._testing_pane.pick_dir_requested.connect(lambda: self._open_testing_pane())
        self._testing_pane.report_requested.connect(self._show_coverage_report)
        self._testing_pane.edit_requested.connect(self._edit_test)
        self._testing_pane.add_requested.connect(self._add_test)
        self._testing_pane.delete_requested.connect(self._delete_test)
        self._testing_pane.run_file_requested.connect(
            lambda path: self._run_tests(files=[path]))
        self._testing_pane.new_file_requested.connect(self._new_test_file)
        self._testing_pane.overlay_toggled.connect(lambda _on: self._apply_coverage_overlays())
        self._test_run_job = None

        self._testing_dock = QDockWidget("Testing", self)
        self._testing_dock.setObjectName("TestingDock")
        self._testing_dock.setWidget(self._testing_pane)
        self._testing_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.tabifyDockWidget(self._customizer_dock, self._testing_dock)
        self._testing_dock.hide()

        # --- Docs dock (right, bottom — tabbed with Customizer/Animate/AI Chat) ---
        self._docs_pane = DocsPane()
        self._docs_pane.goto_line.connect(self._goto_source_line)
        self._docs_pane.refresh_requested.connect(self._refresh_docs_pane)
        self._docs_pane.source_fn = self._current_docs_source

        self._docs_dock = QDockWidget("Docs", self)
        self._docs_dock.setObjectName("DocsDock")
        self._docs_dock.setWidget(self._docs_pane)
        self._docs_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.tabifyDockWidget(self._customizer_dock, self._docs_dock)
        self._docs_dock.hide()
        # Building a preview runs every Example, so it happens when the pane
        # is actually on screen -- never in the background for a hidden dock.
        self._docs_dock.visibilityChanged.connect(
            lambda visible: self._refresh_docs_pane() if visible else None)

        # --- Color List dock (right, bottom — tabbed with the rest) ---
        # A pane, not a window: a colour copied from it can be pasted into
        # the editor without closing anything first (#766).
        self._color_list_dock = QDockWidget("Color List", self)
        self._color_list_dock.setObjectName("ColorListDock")
        self._color_list_pane = ColorListPane()
        self._color_list_pane.insert_requested.connect(self._insert_color)
        self._color_list_dock.setWidget(self._color_list_pane)
        self._color_list_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.tabifyDockWidget(self._customizer_dock, self._color_list_dock)
        self._color_list_dock.hide()

        # --- Console dock (bottom) ---
        self._console = ConsoleWidget()
        self._console.setReadOnly(True)
        self._console.setFont(QFont("Menlo", ConsoleWidget.DEFAULT_POINT_SIZE))
        self._console.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._console.customContextMenuRequested.connect(self._console_context_menu)

        self._console_dock = QDockWidget("Console", self)
        self._console_dock.setObjectName("ConsoleDock")
        self._console_dock.setWidget(self._console)
        self._console_dock.setAllowedAreas(Qt.DockWidgetArea.AllDockWidgetAreas)
        self.addDockWidget(Qt.DockWidgetArea.BottomDockWidgetArea, self._console_dock)
        for dock in self.findChildren(QDockWidget):
            dock.topLevelChanged.connect(
                lambda floating, d=dock: floating and QTimer.singleShot(0, lambda: self._give_window_buttons(d)))

        self._status_bar = QStatusBar()
        self.setStatusBar(self._status_bar)
        self._vpt_label = QLabel("")
        self._vpt_label.setToolTip("Viewport Translate ($vpt)")
        self._status_bar.addWidget(self._vpt_label)

        self._vpr_label = QLabel("")
        self._vpr_label.setToolTip("Viewport Rotation ($vpr)")
        self._status_bar.addWidget(self._vpr_label)

        self._vpd_label = QLabel("")
        self._vpd_label.setToolTip("Viewport Distance ($vpd)")
        self._status_bar.addWidget(self._vpd_label)

        self._vpf_label = QLabel("")
        self._vpf_label.setToolTip("Viewport FOV ($vpf)")
        self._status_bar.addWidget(self._vpf_label)

        for _lbl, _var in (
            (self._vpt_label, "$vpt"),
            (self._vpr_label, "$vpr"),
            (self._vpd_label, "$vpd"),
            (self._vpf_label, "$vpf"),
        ):
            _lbl.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            _lbl.customContextMenuRequested.connect(
                lambda pos, lbl=_lbl, var=_var: self._vp_label_context_menu(var, lbl, pos)
            )

        self._coord_label = QLabel("")
        self._status_bar.addWidget(self._coord_label)

        self._size_label = QLabel("")
        self._size_label.setToolTip("Viewport size (pixels)")
        self._status_bar.addPermanentWidget(self._size_label)

        self._fps_label = QLabel("")
        self._status_bar.addPermanentWidget(self._fps_label)
        self._fps_timer = QTimer(self)
        self._fps_timer.timeout.connect(self._update_fps)
        self._fps_timer.start(1000)

    def _console_context_menu(self, pos):
        menu = self._console.createStandardContextMenu()
        name_value = self._console.value_at(pos)
        if name_value is not None:
            name, value = name_value
            from belfryscad.window.data_viewers import build_viewer_menu
            view_sub = QMenu(f"View '{name}' as...", self._console)
            build_viewer_menu(view_sub, name, value, self._console)
            if not view_sub.isEmpty():
                menu.addSeparator()
                menu.addMenu(view_sub)
        menu.addSeparator()
        menu.addAction("Clear Console", self._console.clear)
        menu.exec(self._console.mapToGlobal(pos))

    @staticmethod
    def _toolbar_icon(name: str) -> QIcon:
        path = _ICONS_DIR / f"toolbar-{name}.svg"
        return themed_icon(path) if path.exists() else QIcon()

    @staticmethod
    def _set_toolbar_icon(action, name: str) -> None:
        """Give `action` the `toolbar-{name}` icon, kept correct across a
        light/dark switch."""
        path = _ICONS_DIR / f"toolbar-{name}.svg"
        if path.exists():
            apply_themed_icon(action, path)
        else:
            action.setIcon(QIcon())

    @staticmethod
    def _new_toolbar(title: str, name: str) -> QToolBar:
        # Movable and floatable, so each can be dragged to any edge of the
        # window or off it; the layout saved on quit keeps wherever it went.
        tb = QToolBar(title)
        tb.setObjectName(name)
        tb.setIconSize(QSize(28, 28))
        tb.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonIconOnly)
        return tb

    def _make_toolbars(self):
        # "MainToolBar" kept as the editor toolbar's name, so a saved layout
        # that hid the old single toolbar still hides this one.
        tb = self._new_toolbar("Editor Toolbar", "MainToolBar")
        vtb = self._new_toolbar("3D View Toolbar", "ViewToolBar")
        ttb = self._new_toolbar("Tools Toolbar", "ToolsToolBar")

        self._act_new = QAction("New", self)
        self._set_toolbar_icon(self._act_new, "new")
        self._act_new.setToolTip("New (Ctrl+N)")
        self._act_new.triggered.connect(self._file_new)
        tb.addAction(self._act_new)

        self._act_open = QAction("Open", self)
        self._set_toolbar_icon(self._act_open, "open")
        self._act_open.setToolTip("Open (Ctrl+O)")
        self._act_open.triggered.connect(self._open_file)
        tb.addAction(self._act_open)

        self._act_save_tb = QAction("Save", self)
        self._set_toolbar_icon(self._act_save_tb, "save")
        self._act_save_tb.setToolTip("Save (Ctrl+S)")
        self._act_save_tb.triggered.connect(self._save_file)
        tb.addAction(self._act_save_tb)

        self._act_export = QAction("Export", self)
        self._set_toolbar_icon(self._act_export, "export")
        self._act_export.setToolTip("Export…")
        self._act_export.triggered.connect(self._export)
        tb.addAction(self._act_export)

        self._act_quick_export_tb = QAction("Quick Export", self)
        self._set_toolbar_icon(self._act_quick_export_tb, "quick-export")
        self._act_quick_export_tb.setToolTip("Quick Export (F7): the last export's format and options")
        self._act_quick_export_tb.triggered.connect(self._quick_export)
        tb.addAction(self._act_quick_export_tb)

        tb.addSeparator()

        self._act_undo = self._undo_group.createUndoAction(self, "&Undo")
        self._set_toolbar_icon(self._act_undo, "undo")
        # setShortcutS, plural: the standard key is a LIST of bindings per
        # platform and setShortcut() takes only the first one. That is why
        # Ctrl+Shift+Z did nothing on Windows (issue #377) -- Qt lists it
        # for Redo there, behind Ctrl+Y, and only Ctrl+Y was ever bound.
        self._act_undo.setShortcuts(QKeySequence.StandardKey.Undo)
        self._act_undo.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        tb.addAction(self._act_undo)

        self._act_redo = self._undo_group.createRedoAction(self, "&Redo")
        self._set_toolbar_icon(self._act_redo, "redo")
        self._act_redo.setShortcuts(redo_shortcuts())
        self._act_redo.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        tb.addAction(self._act_redo)

        tb.addSeparator()

        self._act_preview = QAction("Preview", self)
        self._set_toolbar_icon(self._act_preview, "preview")
        self._act_preview.setToolTip("Preview (F5): shows # and % objects, $preview is true")
        self._act_preview.triggered.connect(lambda: self._render())
        tb.addAction(self._act_preview)

        self._act_render = QAction("Render", self)
        self._set_toolbar_icon(self._act_render, "render")
        self._act_render.setToolTip("Render (F6): the model as exported, $preview is false")
        self._act_render.triggered.connect(lambda: self._render(preview=False))
        tb.addAction(self._act_render)

        self._act_debug_tb = QAction("Debug", self)
        self._set_toolbar_icon(self._act_debug_tb, "debug")
        self._act_debug_tb.setToolTip("Debug (Shift+F6)")
        self._act_debug_tb.setShortcut(QKeySequence("Shift+F6"))
        self._act_debug_tb.triggered.connect(self._start_debug)
        tb.addAction(self._act_debug_tb)

        self._act_animate_tb = QAction("Animate", self)
        self._set_toolbar_icon(self._act_animate_tb, "animate")
        self._act_animate_tb.setToolTip("Animate (F9)")
        self._act_animate_tb.setShortcut(QKeySequence(Qt.Key.Key_F9))
        self._act_animate_tb.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._act_animate_tb.triggered.connect(self._show_animate)

        # The view presets, as their own group. Their View-menu twins are
        # built later (_make_menus runs after this), so these carry their own
        # handlers rather than reusing those QActions -- both just call
        # _set_view, which is the whole of what the menu items do.
        for label, preset, tip in (
            ("Top View",       "top",    "View from Top (Ctrl+4)"),
            ("Bottom View",    "bottom", "View from Bottom (Ctrl+5)"),
            ("Left View",      "left",   "View from Left (Ctrl+6)"),
            ("Right View",     "right",  "View from Right (Ctrl+7)"),
            ("Front View",     "front",  "View from Front (Ctrl+8)"),
            ("Back View",      "back",   "View from Back (Ctrl+9)"),
            ("Isometric View", "iso",    "Reset orientation to isometric (Ctrl+0)"),
            ("View All",       "all",    "Zoom to fit the whole model (Shift+Ctrl+V)"),
            ("Center",         "center", "Put the origin back in the middle (Shift+Ctrl+0)"),
        ):
            act = QAction(label, self)
            self._set_toolbar_icon(act, f"view-{preset}")
            act.setToolTip(tip)
            act.triggered.connect(lambda _=False, p=preset: self._set_view(p))
            vtb.addAction(act)

        # Spin and Stereo join Animate here from _setup_menus, which builds
        # their actions after this runs.
        ttb.addAction(self._act_animate_tb)
        ttb.addSeparator()
        ttb.addAction(self._act_measure_distance)
        ttb.addAction(self._act_measure_angle)
        ttb.addAction(self._act_measure_features)

        return tb, vtb, ttb

    # ------------------------------------------------------------------
    # Menus
    # ------------------------------------------------------------------

    def _setup_menus(self):
        mb = self.menuBar()

        # File
        file_menu = mb.addMenu("&File")
        self._add_action(file_menu, "&New", self._file_new, QKeySequence.StandardKey.New)
        self._add_action(file_menu, "&Open…", self._open_file, QKeySequence.StandardKey.Open)
        self._recent_menu = file_menu.addMenu("Open Recen&t")
        self._examples_menu = file_menu.addMenu("&Examples")
        self._examples_menu.aboutToShow.connect(self._populate_examples_menu)
        self._rebuild_recent_menu()
        file_menu.addSeparator()
        self._add_action(file_menu, "&Close", self._close_current_tab, QKeySequence.StandardKey.Close)
        self._add_action(file_menu, "&Save", self._save_file, QKeySequence.StandardKey.Save)
        self._add_action(file_menu, "Save &As…", self._save_file_as, QKeySequence.StandardKey.SaveAs)
        self._add_action(file_menu, "Save A&ll", self._save_all, QKeySequence("Ctrl+Alt+S"))
        self._add_action(file_menu, "&Reload", self._reload_current, QKeySequence("Ctrl+R"))
        file_menu.addSeparator()
        self._add_action(file_menu, "E&xport…", self._export, QKeySequence("Ctrl+E"))
        # OpenSCAD's F7 is Export as STL; this is the same reflex for
        # whatever format was exported last (#791).
        self._add_action(file_menu, "Quic&k Export…", self._quick_export, QKeySequence("F7"))
        self._add_action(file_menu, "Export as &Image…", self._export_image)
        file_menu.addSeparator()
        self._add_action(file_menu, "Play &Demo Script…", self._play_demo)
        self._act_record_demo = self._add_action(file_menu, "Record De&mo Script", self._record_demo)
        self._act_record_demo.setCheckable(True)
        file_menu.addSeparator()
        self._add_action(file_menu, "&Quit", self.close, QKeySequence.StandardKey.Quit)

        # Edit
        edit_menu = mb.addMenu("&Edit")
        edit_menu.addAction(self._act_undo)
        edit_menu.addAction(self._act_redo)
        edit_menu.addSeparator()
        self._add_action(edit_menu, "Cu&t", self._edit_cut, QKeySequence.StandardKey.Cut)
        self._add_action(edit_menu, "&Copy", self._edit_copy, QKeySequence.StandardKey.Copy)
        self._add_action(edit_menu, "&Paste", self._edit_paste, QKeySequence.StandardKey.Paste)
        self._add_action(edit_menu, "Select &All", self._edit_select_all, QKeySequence.StandardKey.SelectAll)
        edit_menu.addSeparator()
        self._add_action(edit_menu, "E&xpand Selection", self._selection_expand)
        self._add_action(edit_menu, "Co&ntract Selection", self._selection_contract)
        edit_menu.addSeparator()
        # Tagged so the editor knows whether Tab and Shift+Tab are still theirs (#830).
        self._add_action(edit_menu, "&Indent", self._indent, QKeySequence("Tab")).setProperty("editorKey", "indent")
        self._add_action(edit_menu, "U&ndent", self._undent, QKeySequence("Shift+Tab")).setProperty("editorKey", "undent")
        # VS Code's three (#830): Ctrl+/ toggles; Comment only ever adds and
        # Uncomment only ever removes.
        self._add_action(edit_menu, "Toggle Comm&ent", self._toggle_comment, QKeySequence("Ctrl+/"))
        self._add_action(edit_menu, "C&omment", self._comment)
        self._add_action(edit_menu, "Unco&mment", self._uncomment, QKeySequence("Ctrl+Shift+/"))
        # The editor's own Option+Up/Down, made findable. Alt is Option on
        # macOS, so the menu shows the same keys the editor already takes.
        self._add_action(edit_menu, "Mo&ve Line Up", lambda: self._move_lines(-1), QKeySequence("Alt+Up"))
        self._add_action(edit_menu, "Move Line Do&wn", lambda: self._move_lines(1), QKeySequence("Alt+Down"))
        self._add_action(edit_menu, "Convert Ta&bs to Spaces", self._convert_tabs_to_spaces)
        edit_menu.addSeparator()
        # OpenSCAD's Alt+Ins. Macs have no Insert key; the menu and the
        # editor's right-click menu reach it there.
        self._add_action(edit_menu, "Insert Temp&late…", self._insert_template, QKeySequence("Alt+Ins"))
        self._add_action(edit_menu, "Mana&ge Templates…", self._manage_templates)
        edit_menu.addSeparator()
        self._add_action(edit_menu, "Increase Font &Size", self._font_size_increase, QKeySequence("Ctrl++"))
        self._add_action(edit_menu, "Decrease Font Si&ze", self._font_size_decrease, QKeySequence("Ctrl+-"))
        # No Ctrl+0: that is Isometric, as in OpenSCAD.
        self._add_action(edit_menu, "Reset &Font Size", self._font_size_reset)
        edit_menu.addSeparator()
        self._add_action(edit_menu, "Cop&y Viewport Image", self._copy_viewport_image,
                         QKeySequence("Ctrl+Shift+C"))
        edit_menu.addSeparator()
        self._add_action(edit_menu, "&Find…", self._find, QKeySequence.StandardKey.Find)
        act_replace = self._add_action(edit_menu, "Fin&d && Replace…", self._find_replace)
        # StandardKey.Replace alone leaves this unbound on macOS -- Qt has no
        # default there, so the menu item had no shortcut at all. Ctrl+Shift+F
        # renders as ⇧⌘F on macOS and rides alongside the standard binding
        # (Ctrl+H) elsewhere rather than replacing it. Empty sequences are
        # filtered out so a platform without a default gets one entry, not a
        # blank one that would display as a stray separator in the menu.
        #
        # NOT Ctrl+Alt+F (⌥⌘F, which is the macOS convention and what this
        # first shipped as): on a real keyboard it was displayed but did
        # nothing, although the action was enabled and correctly bound. Why is
        # not known. It is NOT that Option rewrites the letter (⌥F types ƒ)
        # and so defeats the menu bar -- that was the explanation given here,
        # and Save All's ⌥⌘S, the same shape, works (checked on a real
        # keyboard, 2026-09-28).
        act_replace.setShortcuts([s for s in (QKeySequence(QKeySequence.StandardKey.Replace),
                                               QKeySequence("Ctrl+Shift+F")) if not s.isEmpty()])
        # Ctrl+' (⌘' on macOS, Xcode's Jump to Next Issue), not OpenSCAD's
        # Ctrl+Alt+E: Ctrl+Alt is AltGr on Windows, where Ctrl+Alt+E types a
        # euro sign on many layouts. On macOS ⌥E is a dead accent key, which
        # may or may not reach the menu bar; untested.
        self._add_action(edit_menu, "&Jump to Next Error", self._jump_to_next_error, QKeySequence("Ctrl+'"))
        edit_menu.addSeparator()
        # OpenSCAD's keys. Set from here only, never by clicking the gutter,
        # whose left column toggles breakpoints.
        self._add_action(edit_menu, "Toggle Boo&kmark", self._toggle_bookmark, QKeySequence("Ctrl+F2"))
        self._add_action(edit_menu, "Ne&xt Bookmark", lambda: self._jump_to_bookmark(True), QKeySequence("F2"))
        self._add_action(edit_menu, "Pre&vious Bookmark", lambda: self._jump_to_bookmark(False), QKeySequence("Shift+F2"))
        edit_menu.addSeparator()
        # OpenSCAD's Fold/Unfold All, with no key, as there (#928); both can
        # be given one in Preferences > Keyboard.
        self._add_action(edit_menu, "Fold/&Unfold", self._fold_unfold)
        self._add_action(edit_menu, "Fold/Unfold &All", self._fold_unfold_all)
        edit_menu.addSeparator()
        self._act_word_wrap = QAction("&Word Wrap", self, checkable=True)
        self._act_word_wrap.triggered.connect(self._toggle_word_wrap)
        edit_menu.addAction(self._act_word_wrap)
        edit_menu.addSeparator()
        self._act_read_only = QAction("Read &Only", self, checkable=True)
        self._act_read_only.triggered.connect(self._toggle_read_only)
        edit_menu.addAction(self._act_read_only)
        edit_menu.addSeparator()
        prefs_act = self._add_action(edit_menu, "Preference&s…", self._open_preferences, QKeySequence("Ctrl+,"))
        prefs_act.setMenuRole(QAction.MenuRole.PreferencesRole)

        # Design
        design_menu = mb.addMenu("&Design")
        self._act_auto_reload = self._add_checkable(
            design_menu, "&Automatic Reload and Preview",
            app_settings().value(
                "autoReload", False, type=bool),
            self._set_auto_reload)
        # Off, a drag edits the code and leaves the moved part held on
        # screen until F5/F6: for a model slow to preview (#838).
        self._act_preview_after_drag = self._add_checkable(
            design_menu, "Preview After &Drag",
            app_settings().value("previewAfterDrag", True, type=bool),
            lambda on: app_settings().setValue("previewAfterDrag", bool(on)))
        design_menu.addSeparator()
        # OpenSCAD's Reload and Preview, Preview and Render, and their keys.
        # Preview is the norm -- every automatic render is one -- and Render
        # is asked for, or done by Export, which needs $preview false (#884).
        self._add_action(design_menu, "&Reload and Preview", self._reload_and_preview, QKeySequence("F4"))
        self._add_action(design_menu, "&Preview", lambda: self._render(), QKeySequence("F5"))
        self._act_render_menu = self._add_action(design_menu, "R&ender", lambda: self._render(preview=False),
                                                 QKeySequence("F6"))
        self._add_action(design_menu, "Render with &Profiling", lambda: self._render(profile=True, preview=False))
        self._add_action(design_menu, "S&how Profile Report…", self._show_profile_report)
        design_menu.addSeparator()
        # OpenSCAD's Design > 3D Print, and its key. A slicer is the one
        # hand-off that reaches every printer -- see belfryscad/slicers.py.
        self._add_action(design_menu, "&Send to Slicer", self._send_to_slicer, QKeySequence("F8"))
        self._add_action(design_menu, "Ch&oose Slicer…", self._choose_slicer)
        design_menu.addSeparator()
        # Tests are project-wide, not per-file, so this asks for a directory
        # rather than acting on the current tab. Coverage comes from a test
        # run or not at all -- see window/testing.py.
        self._add_action(design_menu, "Run &Tests…", self._open_testing_pane)
        design_menu.addSeparator()
        measure_menu = design_menu.addMenu("&Measure")
        measure_menu.addAction(self._act_measure_distance)
        measure_menu.addAction(self._act_measure_angle)
        measure_menu.addAction(self._act_measure_features)
        measure_menu.addSeparator()
        self._add_action(measure_menu, "&Clear Measurements",
                          self._clear_measurements)
        design_menu.addSeparator()
        self._add_action(design_menu, "&Check Validity", self._check_validity)
        self._add_action(design_menu, "D&ump CSG Tree to Console", self._dump_csg_tree)
        design_menu.addSeparator()
        self._add_action(design_menu, "&Flush Caches", self._flush_caches)
        design_menu.addSeparator()
        self._add_action(design_menu, "Use &Library…", self._open_use_library)
        self._add_action(design_menu, "Mana&ge Libraries…", self._open_library_manager)

        # View
        view_menu = mb.addMenu("&View")
        self._view_preset_actions = {}
        for label, preset, key in (
            ("&Top",       "top",    "Ctrl+4"),
            ("&Bottom",    "bottom", "Ctrl+5"),
            ("&Left",      "left",   "Ctrl+6"),
            ("&Right",     "right",  "Ctrl+7"),
            ("&Front",     "front",  "Ctrl+8"),
            ("Bac&k",      "back",   "Ctrl+9"),
            ("Is&ometric", "iso",    "Ctrl+0"),
            ("View &All",  "all",    "Shift+Ctrl+V"),
            ("Ce&nter",    "center", "Shift+Ctrl+0"),
        ):
            act = self._add_action(view_menu, label,
                             lambda p=preset: self._set_view(p),
                             QKeySequence(key))
            # Read by the orientation cube's right-click menu, which shows
            # these shortcuts beside the same views.
            self._view_preset_actions[preset] = act
            # ApplicationShortcut, not the default WindowShortcut: these must
            # fire while a data-viewer dialog (incl. a modal "Edit as..."
            # editor) is the active window, not just the main window — Qt's
            # shortcut dispatch otherwise suppresses WindowShortcut-context
            # actions owned by a non-active top-level widget whenever any
            # modal widget is active, regardless of ApplicationModal vs.
            # WindowModal.
            act.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        view_menu.addSeparator()
        aspect_menu = view_menu.addMenu("Aspect &Ratio")
        for label, ratio in aspect_frame.RATIOS:
            self._add_action(aspect_menu, label,
                             lambda r=ratio: self._set_viewport_aspect(r))
        # Splits of the current tab's editor, beside or below the view last
        # worked in (#506); the editor's right-click menu has them too.
        self._add_action(view_menu, "Split Editor Rig&ht",
                         lambda: self._split_view(Qt.Orientation.Horizontal),
                         QKeySequence("Ctrl+\\"))
        self._add_action(view_menu, "Split Editor Belo&w",
                         lambda: self._split_view(Qt.Orientation.Vertical),
                         QKeySequence("Ctrl+Shift+\\"))
        self._act_close_split = self._add_action(view_menu, "Close Editor Spli&t", self._close_split)
        self._act_close_split.setEnabled(False)
        self._add_action(view_menu, "Reset Panel La&yout",
                         self._reset_panel_layout)
        view_menu.addSeparator()
        self._act_zoom_in = self._add_action(view_menu, "Zoom &In", lambda: self._zoom_viewport(1), QKeySequence("Ctrl+]"))
        self._act_zoom_in.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._act_zoom_out = self._add_action(view_menu, "&Zoom Out", lambda: self._zoom_viewport(-1), QKeySequence("Ctrl+["))
        self._act_zoom_out.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        view_menu.addSeparator()
        self._act_spin = self._add_checkable(view_menu, "&Spin", False, self._toggle_spin)
        self._act_spin.setShortcut(QKeySequence("Ctrl+Meta+1"))
        self._act_spin.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        # The same checkable action on the Tools toolbar, beside Animate
        # (the menus are built after the toolbars, so it is inserted here),
        # so the button and the menu tick can never disagree.
        self._set_toolbar_icon(self._act_spin, "spin")
        self._act_spin.setToolTip("Spin (" + self._act_spin.shortcut().toString(
            QKeySequence.SequenceFormat.NativeText) + ")")
        self._tools_toolbar.insertAction(self._act_animate_tb, self._act_spin)
        self._act_perspective = self._add_checkable(view_menu, "&Perspective", True, self._on_perspective_action)
        self._act_perspective.setShortcut(QKeySequence("Ctrl+Meta+2"))
        self._act_perspective.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        # On the Tools toolbar before Spin, with the viewport's own
        # perspective icon; pressed means perspective, released orthographic.
        apply_themed_icon(self._act_perspective, _ICONS_DIR / "view-perspective.svg")
        self._act_perspective.setToolTip("Perspective (" + self._act_perspective.shortcut().toString(
            QKeySequence.SequenceFormat.NativeText) + "); off is orthographic")
        self._tools_toolbar.insertAction(self._act_spin, self._act_perspective)
        # Stereo is on or off here; WHICH stereo (cross-eyed, wall-eyed or one
        # of three anaglyphs) is Preferences > Viewport > Stereo mode.
        self._stereo_on = False
        self._act_stereo = QAction("Ster&eo", self)
        self._act_stereo.setCheckable(True)
        self._act_stereo.setShortcut(QKeySequence("Ctrl+Meta+3"))
        self._act_stereo.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._act_stereo.triggered.connect(self._set_stereo)
        view_menu.addAction(self._act_stereo)
        self._tools_toolbar.insertAction(self._act_animate_tb, self._act_stereo)
        self._set_stereo(False)
        view_menu.addSeparator()
        self._act_show_edges = self._add_checkable(view_menu, "Show E&dges", False, self._toggle_edges)
        self._act_show_edges.setShortcut(QKeySequence("Ctrl+1"))
        self._act_show_edges.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._act_torch = self._add_checkable(
            view_menu, "&X-ray Flashlight", False, self._toggle_torch)
        self._act_torch.setShortcut(QKeySequence("Ctrl+Shift+X"))
        self._act_torch.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._act_show_axes = self._add_checkable(view_menu, "Sho&w Axes", True, self._toggle_axes)
        self._act_show_axes.setShortcut(QKeySequence("Ctrl+2"))
        self._act_show_axes.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        # Off by default, matching SceneRenderer.show_grid -- see the note
        # there: _add_checkable sets the checkbox before connecting the
        # slot, so this initial value never reaches the renderer.
        self._act_show_grid = self._add_checkable(view_menu, "Show &Grid", False, self._toggle_grid)
        self._act_show_grid.setShortcut(QKeySequence("Ctrl+G"))
        self._act_show_grid.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        self._act_show_scale = self._add_checkable(view_menu, "Show Scale &Markers", True, self._toggle_scale_markers)
        self._act_show_cross = self._add_checkable(view_menu, "Show &Crosshairs", False, self._toggle_crosshairs)
        self._act_show_cross.setShortcut(QKeySequence("Ctrl+3"))
        self._act_show_cross.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        view_menu.addSeparator()  # isolates macOS-injected "Enter Full Screen" (which has an icon) in its own section

        # Window
        window_menu = mb.addMenu("&Window")
        self._add_action(window_menu, "&Minimize", self.showMinimized, QKeySequence("Ctrl+M"))
        self._add_action(window_menu, "&Zoom", self.showMaximized)
        window_menu.addSeparator()
        self._add_action(window_menu, "New &Window", self._new_window, QKeySequence("Ctrl+Shift+N"))
        self._add_action(window_menu, "O&pen in New Window…", self._open_in_new_window)
        self._add_action(window_menu, "Mo&ve Tab to New Window", self._tear_off_tab)
        self._add_action(window_menu, "Re&draw Window", self._redraw_window)
        # Qt's standard "next child" keys (Ctrl+Tab on Windows and Linux,
        # Cmd+Shift+] on macOS) plus, on macOS, the physical Ctrl+Tab -- Qt
        # calls it Meta+Tab there, and its own list offers Cmd+Tab instead,
        # which the system's app switcher takes first. Without it, Ctrl+Tab
        # reached the editor and indented the line.
        mac = sys.platform == "darwin"
        for label, step, std, extra in (
                ("Show &Next Tab", 1, QKeySequence.StandardKey.NextChild, "Meta+Tab"),
                ("Show P&revious Tab", -1, QKeySequence.StandardKey.PreviousChild, "Meta+Shift+Tab")):
            act = self._add_action(window_menu, label, lambda _=False, st=step: self._cycle_tab(st))
            act.setShortcuts(QKeySequence.keyBindings(std) + ([QKeySequence(extra)] if mac else []))
        window_menu.addSeparator()
        self._add_action(window_menu, "Bring All to &Front", self._bring_all_to_front)
        self._add_action(window_menu, "Doc&k All Panes", self._dock_all_panes)
        # Toolbars, panes and the status bar, moved here from the top of View.
        window_menu.addSeparator()
        # toggleViewAction, not a checkable of our own: it follows the
        # toolbar, so a layout restored with a toolbar hidden shows unticked.
        for bar, label in ((self._toolbar, "Show Editor &Toolbar"),
                           (self._view_toolbar, "Show &3D View Toolbar"),
                           (self._tools_toolbar, "Show Too&ls Toolbar")):
            act = bar.toggleViewAction()
            act.setText(label)
            window_menu.addAction(act)
        self._act_show_tabs = self._add_checkable(window_menu, "Show T&ab Bar", True, self._tab_bar_toolbar.setVisible)

        self._act_show_editor = self._editor_dock.toggleViewAction()
        self._act_show_editor.setText("Show &Editor")
        window_menu.addAction(self._act_show_editor)

        self._act_show_console = self._console_dock.toggleViewAction()
        self._act_show_console.setText("Show &Console")
        window_menu.addAction(self._act_show_console)

        self._act_show_debugger = self._debugger_dock.toggleViewAction()
        self._act_show_debugger.setText("Show Debu&gger")
        window_menu.addAction(self._act_show_debugger)

        self._act_show_animate = self._animate_dock.toggleViewAction()
        self._act_show_animate.setText("Show An&imate")
        window_menu.addAction(self._act_show_animate)

        self._act_show_customizer = self._customizer_dock.toggleViewAction()
        self._act_show_customizer.setText("Show C&ustomizer")
        window_menu.addAction(self._act_show_customizer)

        self._act_show_ai_chat = self._ai_chat_dock.toggleViewAction()
        self._act_show_ai_chat.setText("Show AI C&hat")
        window_menu.addAction(self._act_show_ai_chat)

        self._act_show_docs = self._docs_dock.toggleViewAction()
        self._act_show_docs.setText("Show &Docs")
        window_menu.addAction(self._act_show_docs)

        self._act_show_color_list = self._color_list_dock.toggleViewAction()
        self._act_show_color_list.setText("Show Color Li&st")
        window_menu.addAction(self._act_show_color_list)

        self._act_show_status = self._add_checkable(window_menu, "Show Status &Bar", True, self._status_bar.setVisible)
        self._act_show_testing = self._testing_dock.toggleViewAction()
        self._act_show_testing.setText("Sh&ow Testing")
        window_menu.addAction(self._act_show_testing)

        help_menu = mb.addMenu("&Help")
        # Grouped: reading, reference, what's new, something went wrong,
        # then About last, where Windows and Linux put it.
        self._add_action(help_menu, "&Documentation", open_documentation)
        # Ours rather than OpenSCAD's, which cannot list the extensions (#968).
        self._add_action(help_menu, "C&heat Sheet", lambda: open_documentation("Cheat-Sheet"))
        from belfryscad.window.ai_setup import open_guide
        self._add_action(help_menu, "A&I Chat Setup Guide", open_guide)
        help_menu.addSeparator()
        # Not Qt's font database: these are the names text() will accept,
        # read from the evaluator's own index (issue #379).
        self._add_action(help_menu, "&Font List…", lambda: show_font_list(self))
        self._add_action(help_menu, "&Color List", self._show_color_list)
        self._add_action(help_menu, "Show &Library Folder", self._show_library_folder)
        self._add_action(help_menu, "Li&brary Info…", self._show_library_info)
        help_menu.addSeparator()
        self._add_action(help_menu, "&Welcome Screen…", self.show_welcome)
        self._add_action(help_menu, "Show Release &Notes…", lambda: show_release_notes(self))
        self._add_action(help_menu, "Check for &Updates…", lambda: check_for_updates(self))
        help_menu.addSeparator()
        self._add_action(help_menu, "&Report an Issue…", open_issue_tracker)
        # The state dump SIGUSR1 writes, for Windows, which has no SIGUSR1,
        # and for a reporter who doesn't use a terminal (#1038).
        self._add_action(help_menu, "Write Dia&gnostic Report…", self._write_diagnostic_report)
        if sys.platform != "darwin":
            help_menu.addSeparator()    # on macOS About leaves, and would strand it
        # AboutRole moves this into the application menu on macOS, where
        # the platform expects it -- the same reason Preferences carries
        # PreferencesRole above. On Windows and Linux it stays in Help.
        about_act = self._add_action(help_menu, "&About BelfrySCAD", lambda: show_about_dialog(self))
        about_act.setMenuRole(QAction.MenuRole.AboutRole)

    def _add_action(self, menu, label, slot=None, shortcut=None):
        act = QAction(label, self)
        if shortcut:
            act.setShortcut(shortcut)
        if slot:
            act.triggered.connect(lambda checked=False, s=slot: s())
        menu.addAction(act)
        return act

    def _add_checkable(self, menu, label, checked, slot):
        act = QAction(label, self)
        act.setCheckable(True)
        act.setChecked(checked)
        if slot:
            act.toggled.connect(slot)
        menu.addAction(act)
        return act

    # ------------------------------------------------------------------
    # Keyboard shortcuts
    # ------------------------------------------------------------------

    _DEBUG_SHORTCUT_LABELS = {
        "continue": "Continue / Pause", "step_over": "Step Over", "step_into": "Step Into",
        "step_to_child": "Step to Child", "step_out": "Step Out", "restart": "Restart",
        "stop": "Stop",
    }

    def _setup_shortcuts(self):
        from belfryscad.window import shortcuts

        # Every command's keys, configurable in Preferences > Keyboard (#821).
        self._shortcut_bindings = shortcuts.collect(
            self.menuBar(), (self._toolbar, self._view_toolbar, self._tools_toolbar),
            [(f"Debugger > {self._DEBUG_SHORTCUT_LABELS[n]}", sc) for n, sc in self._debug_shortcuts],
            skip_menus=(self._recent_menu, self._examples_menu))
        shortcuts.apply(self._shortcut_bindings, shortcuts.load_overrides(app_settings()))

    # ------------------------------------------------------------------
    # Tab management
    # ------------------------------------------------------------------

    def _file_new(self, *_):
        """File > New; a demo being recorded notes it as @new."""
        if self._demo_recorder is not None:
            self._demo_recorder.note_new()
        return self._new_document()

    def _new_document(self):
        tab = FileTab()
        self._adopt_undo_stack(tab)
        tab.editor._last_revision = tab.editor.document().revision()
        tab.editor.document().contentsChanged.connect(
            lambda t=tab: self._on_editor_changed(t)
        )
        self._wire_editor(tab, tab.editor)
        if hasattr(self, '_act_word_wrap'):
            self._apply_preferences_to_tab(
                tab,
                QFont(load_preference("editor/fontFamily"), load_preference("editor/fontSize", int)),
                load_preference("editor/indentSize", int),
                load_preference("editor/showColumnGuide", bool),
                parse_guide_columns(load_preference("editor/columnGuide")),
            )
            self._apply_word_wrap_to_tab(tab)
        idx = self._tabs.addTab(tab, tab.tab_label())
        self._tabs.setTabToolTip(idx, tab.tooltip_text())
        self._tabs.setCurrentIndex(idx)
        # A new, empty document has nothing rendered, so the previous
        # model must not stay on screen looking like its output.
        self._clear_viewport()
        return tab

    def _wire_editor(self, tab, editor):
        """Connect one view of `tab` -- the primary, or a split -- to the
        window. Only the primary's document feeds _on_editor_changed: a
        split's edits reach it through FileTab._mirror_from."""
        editor.cursorPositionChanged.connect(
            lambda t=tab, e=editor: self._on_editor_cursor_moved(t, e))
        editor.view_focused.connect(lambda t=tab, e=editor: self._on_view_focused(t, e))
        editor.go_to_definition_requested.connect(
            lambda word, t=tab: self._go_to_definition(t, word))
        editor.open_include_requested.connect(
            lambda target, t=tab: self._open_include(t, target))
        editor.edit_parameter_requested.connect(
            lambda word, t=tab: self._edit_customizer_parameter(t, word))
        editor.print_to_console.connect(self._on_debug_print)
        editor.print_value_to_console.connect(self._on_debug_print_value)
        editor.breakpoints_changed.connect(self._on_breakpoints_changed)
        editor.source_edited_externally.connect(lambda t=tab: self._render(t))
        editor.choose_color_requested.connect(self._choose_color)
        editor.replace_with_value_requested.connect(
            lambda name, a, b, t=tab: self._replace_with_value(t, name, a, b))
        editor.value_nudged.connect(
            lambda a, b, txt, t=tab: self._on_value_nudged(t, a, b, txt))
        editor.value_nudge_status.connect(self._on_value_nudge_status)
        editor.use_library_requested.connect(self._open_use_library)
        editor.split_requested.connect(self._split_view)
        editor.close_split_requested.connect(self._close_split)

    def _on_view_focused(self, tab, editor):
        """A different view of `tab` took the focus: the next edit's undo
        step starts from ITS caret, not the last view's (#389)."""
        tab._last_cursor = _cursor_position(editor)
        self._sync_split_actions()

    def _split_view(self, orientation):
        tab = self._current_tab()
        if not tab:
            return
        new = tab.split(tab.views.active, orientation)
        new._last_revision = new.document().revision()
        self._wire_editor(tab, new)
        self._apply_preferences_to_tab(
            tab,
            QFont(load_preference("editor/fontFamily"), load_preference("editor/fontSize", int)),
            load_preference("editor/indentSize", int),
            load_preference("editor/showColumnGuide", bool),
            parse_guide_columns(load_preference("editor/columnGuide")),
            views=[new])
        self._apply_word_wrap_to_tab(tab)
        if tab.root_scope is not None:
            new._update_user_names_here(tab.root_scope, tab._last_parse_path)
        new.setFocus()
        self._sync_split_actions()

    def _close_split(self):
        tab = self._current_tab()
        if tab and tab.close_split(tab.views.active):
            tab.views.active.setFocus()
        self._sync_split_actions()

    def _sync_split_actions(self):
        tab = self._current_tab()
        if hasattr(self, "_act_close_split"):
            self._act_close_split.setEnabled(
                bool(tab) and tab.views.active is not tab.editor)

    def _sync_tab_label(self, idx: int, tab: "FileTab"):
        """Set a tab's label and its tooltip together.

        One call so the two cannot drift: the label is only the basename,
        and the tooltip is what tells two same-named files in different
        directories apart. Every place that renames a tab goes through here.
        """
        self._tabs.setTabText(idx, tab.tab_label())
        self._tabs.setTabToolTip(idx, tab.tooltip_text())

    def _current_tab(self) -> FileTab | None:
        return self._tabs.currentWidget()

    def _update_camera_label(self):
        import numpy as np
        cam = self._viewport._renderer.camera
        vpt = np.asarray(cam.target)
        vpr_x = ((90.0 - float(cam.elevation)) % 360.0 + 360.0) % 360.0
        vpr_y = ((float(cam.roll)) % 360.0 + 360.0) % 360.0
        vpr_z = ((float(cam.azimuth) - 270.0) % 360.0 + 360.0) % 360.0
        vpd = float(cam.distance)
        vpf = float(cam.fov)
        self._vpt_label.setText(f"  Viewport: translate = [{vpt[0]:.2f}, {vpt[1]:.2f}, {vpt[2]:.2f}]")
        self._vpr_label.setText(f"  rotate = [{vpr_x:.1f}, {vpr_y:.1f}, {vpr_z:.1f}]")
        self._vpd_label.setText(f"  dist = {vpd:.1f}")
        self._vpf_label.setText(f"  FoV = {vpf:.1f}")

    def _vp_state_strings(self) -> dict:
        import numpy as np
        cam = self._viewport._renderer.camera
        vpt = np.asarray(cam.target)
        vpr_x = ((90.0 - float(cam.elevation)) % 360.0 + 360.0) % 360.0
        vpr_y = ((float(cam.roll)) % 360.0 + 360.0) % 360.0
        vpr_z = ((float(cam.azimuth) - 270.0) % 360.0 + 360.0) % 360.0
        return {
            "$vpt": f"$vpt = [{vpt[0]:.2f}, {vpt[1]:.2f}, {vpt[2]:.2f}]",
            "$vpr": f"$vpr = [{vpr_x:.1f}, {vpr_y:.1f}, {vpr_z:.1f}]",
            "$vpd": f"$vpd = {float(cam.distance):.1f}",
            "$vpf": f"$vpf = {float(cam.fov):.1f}",
        }

    def _vp_label_context_menu(self, var: str, label: QLabel, pos):
        strings = self._vp_state_strings()
        full = "\n".join(f"{s};" for s in strings.values())
        menu = QMenu(self)
        menu.addAction(f"Copy {var}", lambda: QApplication.clipboard().setText(strings[var]))
        menu.addAction("Copy all $vp* values", lambda: QApplication.clipboard().setText(full))
        menu.exec(label.mapToGlobal(pos))

    def _set_viewport_aspect(self, ratio: float):
        """View ▸ Aspect Ratio: resize the window so the viewport has
        `ratio`. Docks share any change in size, so it is measured and
        corrected a few times rather than computed once."""
        if self.isMaximized() or self.isFullScreen():
            self.showNormal()
        avail = self.screen().availableGeometry()
        for _ in range(4):
            QApplication.processEvents()
            vw, vh = self._viewport.width(), self._viewport.height()
            chrome_w = self.frameGeometry().width() - vw
            chrome_h = self.frameGeometry().height() - vh
            tw, th = aspect_frame.target(vw, vh, ratio, avail.width() - chrome_w,
                                         avail.height() - chrome_h)
            if (tw, th) == (vw, vh):
                break
            self.resize(self.width() + tw - vw, self.height() + th - vh)
        # Back on screen if it grew past an edge.
        g = self.frameGeometry()
        self.move(max(avail.left(), min(g.left(), avail.right() - g.width() + 1)),
                  max(avail.top(), min(g.top(), avail.bottom() - g.height() + 1)))

    def _update_size_label(self, _w: int, _h: int):
        w = self._viewport.width()
        h = self._viewport.height()
        self._size_label.setText(f"({w} × {h})  ")

    def _update_fps(self):
        count = self._viewport._frame_count
        self._viewport._frame_count = 0
        self._fps_label.setText(f"{count} FPS")

    def _tab_changed(self, index):
        tab = self._tabs.widget(index)
        if tab:
            # Undo/Redo act on what you are looking at.
            tab.undo_stack.setActive(True)
            self._sync_split_actions()
            self._customizer_pane.set_file_path(tab.file_path)
            self._customizer_pane.set_overrides(tab.customizer_overrides)
            self._customizer_pane.set_source(tab.editor.toPlainText())
            self._act_read_only.setChecked(tab.editor.isReadOnly())
            self._refresh_docs_pane()
            self._apply_coverage_overlays(tab)

    def _current_docs_source(self):
        """(text, path) of the tab being shown, for the Docs pane."""
        tab = self._current_tab()
        return (tab.editor.toPlainText(), tab.file_path or "") if tab else None

    def _show_color_list(self):
        self._color_list_dock.show()
        self._color_list_dock.raise_()

    def _choose_color(self, literal: str):
        """Editor ▸ Choose Color…: the literal is already selected there;
        show the Color List with its colour selected."""
        self._show_color_list()
        self._color_list_pane.show_literal(literal)

    def _insert_color(self, token: str):
        """Color List ▸ Insert: `token` in place of the editor's
        selection, in the selection's own shape if it is a colour vector
        (`insertion_for`), left selected so another Insert swaps it.
        Replacing a colour literal is a finished edit, so it renders, as
        Edit as... does; inserting into other text is still typing."""
        from belfryscad.window.color_literals import color_for_name, insertion_for, looks_like_color_vector
        tab = self._current_tab()
        if tab is None:
            return
        editor = tab.editor
        cur = editor.textCursor()
        selected = cur.selectedText()
        new = insertion_for(selected, token)
        start = cur.selectionStart()
        editor.replace_span(start, cur.selectionEnd(), new)
        cur = editor.textCursor()
        cur.setPosition(start)
        cur.setPosition(start + len(new), QTextCursor.MoveMode.KeepAnchor)
        editor.setTextCursor(cur)
        s = selected.strip()
        was_color = (s.startswith('"') and color_for_name(s[1:-1]) is not None) or \
            (s.startswith("[") and looks_like_color_vector(s[1:-1].split(",")) is not None)
        if was_color:
            editor.source_edited_externally.emit()

    def _refresh_docs_pane(self):
        """Rebuild the Docs preview from the live editor buffer, if the pane
        is showing. Not wired to text changes: a rebuild renders every
        Example, which is far too much work for a keystroke."""
        if not self._docs_dock.isVisible():
            return
        tab = self._current_tab()
        if tab:
            self._docs_pane.refresh(tab.editor.toPlainText(), tab.file_path or "")

    def _toggle_bookmark(self):
        editor = self._current_editor()
        if editor is not None:
            editor.toggle_bookmark()

    def _jump_to_bookmark(self, forward: bool):
        editor = self._current_editor()
        if editor is None:
            return
        if editor.jump_to_bookmark(forward):
            editor.setFocus()
        else:
            self.statusBar().showMessage("No bookmarks in this tab. Edit ▸ Toggle Bookmark (Ctrl+F2) sets one.", 3000)

    def _jump_to_next_error(self):
        """Edit ▸ Jump to Next Error: put the cursor on the marked syntax
        error. OpenSCAD's cycles through its error markers, and only a parse
        error ever sets one; here too there is at most one, so "next" is it."""
        editor = self._current_editor()
        pos = editor.error_position() if editor is not None else None
        if pos is None:
            self.statusBar().showMessage("No error to jump to.", 3000)
            return
        cursor = editor.textCursor()
        cursor.setPosition(pos)
        editor.setTextCursor(cursor)
        editor.centerCursor()
        editor.setFocus()

    def _goto_source_line(self, line: int):
        """Put the cursor on 1-based `line` of the current editor."""
        editor = self._current_editor()
        if editor is None:
            return
        block = editor.document().findBlockByNumber(max(0, line - 1))
        if not block.isValid():
            return
        cursor = editor.textCursor()
        cursor.setPosition(block.position())
        editor.setTextCursor(cursor)
        editor.centerCursor()
        editor.setFocus()

    def _toggle_read_only(self, enabled: bool):
        tab = self._current_tab()
        if not tab:
            return
        tab.editor.setReadOnly(enabled)
        idx = self._tabs.indexOf(tab)
        self._sync_tab_label(idx, tab)

    def _confirm_unsaved(self, tab) -> bool:
        """True if it's OK to proceed past `tab`'s unsaved changes (there
        were none, they were discarded, or they were saved successfully);
        False if the caller should abort (user cancelled, or save
        failed). Shared by _close_tab and closeEvent, the two places that
        need to prompt before discarding a modified tab."""
        if not tab.is_modified or self.skip_unsaved_prompts:
            return True
        reply = QMessageBox.question(
            self, "Unsaved Changes",
            f"Save changes to {tab.display_name()}?",
            QMessageBox.StandardButton.Save |
            QMessageBox.StandardButton.Discard |
            QMessageBox.StandardButton.Cancel,
        )
        if reply == QMessageBox.StandardButton.Cancel:
            return False
        if reply == QMessageBox.StandardButton.Save:
            self._tabs.setCurrentIndex(self._tabs.indexOf(tab))
            if not self._save_file():
                return False
        return True

    def _save_backup(self, tab, source: str):
        """OpenSCAD's crash backup (#864): rendering a buffer with unsaved
        edits first writes it to <name>-backup-XXXXXXXX.scad in
        backups_dir(), one file per tab, rewritten at each render and
        removed when the tab closes -- so one survives only a crash or a
        kill, which is when it is wanted."""
        if not tab.is_modified:
            return
        try:
            if tab.backup_path is None:
                folder = backups_dir()
                os.makedirs(folder, exist_ok=True)
                base = os.path.splitext(os.path.basename(str(tab.file_path)))[0] if tab.file_path else "unsaved"
                fd, tab.backup_path = tempfile.mkstemp(prefix=f"{base}-backup-", suffix=".scad", dir=folder)
                os.close(fd)
            with open(tab.backup_path, "w", encoding="utf-8", newline="") as f:
                f.write(source)
        except OSError as e:
            self.log(f"WARNING: Cannot save backup file: {e}")
            return
        self.log(f"Saved backup file: {tab.backup_path}")

    @staticmethod
    def _drop_backup(tab):
        if tab is not None and tab.backup_path is not None:
            try:
                os.remove(tab.backup_path)
            except OSError:
                pass
            tab.backup_path = None

    def _close_tab(self, index, confirm=True):
        tab = self._tabs.widget(index)
        if confirm and tab and not self._confirm_unsaved(tab):
            return
        if confirm and tab and self._demo_recorder is not None:
            self._demo_recorder.note_close(index)
        if tab:
            self._drop_backup(tab)
            if self._debug_tab is tab:
                self._on_debug_stop()
            if self._rendered_tab is tab:
                # Its geometry is still on screen with nothing behind it.
                self._clear_viewport()
            if tab.file_path:
                get_document_manager().unregister(tab.file_path, tab.editor)
            self._undo_group.removeStack(tab.undo_stack)
            self._drop_model(tab)
        self._tabs.removeTab(index)
        self._refresh_watched_files()
        if self._tabs.count() == 0 and confirm:
            self._new_document()
        self._show_current_model()

    def _close_current_tab(self):
        self._close_tab(self._tabs.currentIndex())

    def _play_demo(self, path=None):
        """File > Play Demo Script... (#1082); see window/demo_player.py."""
        from belfryscad.window import demo_player
        if self._demo_player is not None:
            self._demo_player.stop()
        if self._demo_recorder is not None:
            self._record_demo()         # stop recording first; the script opens
        tab = self._current_tab()
        text = None
        if path is None and tab is not None and (
                getattr(tab, "is_demo", False) or str(tab.file_path or "").endswith(".demo")):
            # The demo in front, unsaved edits and all -- a recording, or a
            # .demo file being tidied -- played into a tab of its own.
            text = tab.editor.toPlainText()
        elif path is None:
            start = (os.path.dirname(tab.file_path) if tab and tab.file_path
                     else file_dialog_dir())
            path, _ = QFileDialog.getOpenFileName(
                self, "Play Demo Script", start,
                "Demo scripts (*.demo *.txt);;All files (*)")
            if not path:
                return
        name = os.path.basename(path) if path else tab.tab_label()
        try:
            if text is None:
                with open(path, encoding="utf-8") as f:
                    text = f.read()
            steps = demo_player.parse(text)
        except (OSError, UnicodeDecodeError, demo_player.DemoScriptError) as e:
            self.log(f"ERROR: Demo script {name}: {e}")
            return
        # @open looks in the script's folder: the file's, or for a recording
        # not yet saved, the folder it was recorded in.
        if path:
            base = os.path.dirname(os.path.abspath(path))
        elif tab.file_path:
            base = os.path.dirname(tab.file_path)
        else:
            base = getattr(tab, "demo_base", None)
        if self._current_editor() is None or (
                path is None and (steps[:1] or [("",)])[0][0] not in ("new", "tab", "open")):
            self._new_document()        # never type into the script itself
        self._demo_player = demo_player.DemoPlayer(self, steps, base)
        self._demo_player.start()

    def _record_demo(self):
        """File > Record Demo Script (#1082): the first choice starts
        recording in the tab in front, the second stops and opens the script in
        another, ready to tidy and play."""
        from belfryscad.window import demo_player
        if self._demo_recorder is None:
            if self._demo_player is not None:
                self._demo_player.stop()
            self._demo_recorder = demo_player.DemoRecorder(self)
            self._act_record_demo.setChecked(True)
            return
        script = self._demo_recorder.finish()
        base = self._demo_recorder.base
        self._demo_recorder = None
        self._act_record_demo.setChecked(False)
        tab = self._new_document()
        tab.is_demo = True
        tab.demo_base = base
        tab.suggested_name = "demo.demo"
        tab.editor.setPlainText(script)
        self._sync_tab_label(self._tabs.indexOf(tab), tab)
        self.log("Demo recorded: File > Play Demo Script plays it.")

    def _redraw_window(self):
        """Give this window a new native window, keeping everything in it.

        For #703: after the displays disconnect and reconnect, a window can
        go on drawing while nothing it draws reaches the screen, though a
        new window works. Destroying the platform window and showing the
        widget again builds a fresh one in place; tabs, panes, the 3D view
        and its GL state, position, size and state all carry over (checked
        on a real window with a rendered model: the frame is identical).
        """
        handle = self.windowHandle()
        if handle is None:
            return
        handle.destroy()
        self.show()
        self.raise_()
        self.activateWindow()

    def _tear_off_tab(self):
        """Move the current tab into a new window, unsaved edits and all.

        The last tab moves too, and its window closes behind it: that is
        the way out of a window that has stopped reaching the screen (#703),
        where a new window still works. The text is in the new window before
        the old tab goes, so nothing asks to save it.
        """
        tab = self._current_tab()
        if tab is None:
            return
        file_path = tab.file_path
        text = tab.editor.toPlainText()
        is_modified = tab.is_modified
        win = MainWindow()
        win.show()
        if file_path:
            win.open_file_by_path(file_path)
        win_tab = win._current_tab()
        if win_tab and (is_modified or not file_path):
            win_tab.editor.setPlainText(text)
            win_tab._last_text = text
            win_tab.is_modified = is_modified
        last = self._tabs.count() == 1
        self._close_tab(self._tabs.currentIndex(), confirm=False)
        if last:
            self.close()

    def _on_editor_cursor_moved(self, tab, editor):
        """Keep `_last_cursor` current while the cursor moves WITHOUT an edit.

        `_TextEditCmd` takes its `cursor_before` from `_last_cursor`, and
        until this existed that was only ever written by `_on_editor_changed`
        -- i.e. it held the cursor as it stood at the END of the previous
        edit. Click elsewhere, type, undo, and the cursor landed where the
        previous edit had finished (#389). Qt emits cursorPositionChanged
        BEFORE contentsChanged for a keystroke, so a keystroke's own move
        must be ignored here or it would overwrite the very position the
        pending `_on_editor_changed` is about to use: the document
        revision tells the two apart.
        """
        if getattr(tab, '_suppress_text_undo', False):
            return
        # Only the view being worked in: the others' carets move when an
        # edit is copied into them.
        if editor is not tab.views.active:
            return
        if editor.document().revision() != getattr(editor, '_last_revision', -1):
            return
        tab._last_cursor = _cursor_position(editor)

    def _log_modified_diagnostic(self, tab):
        """Why did this tab just become modified? For #394, which nobody can
        reproduce outside Windows file association: BELFRYSCAD_DEBUG_MODIFIED=1
        logs, to the console and stderr, who changed the document and where
        the text first differs from what was loaded.
        """
        import sys
        import traceback
        before = getattr(tab, "_last_text", "")
        after = tab.editor.toPlainText()
        i = next((k for k, (a, b) in enumerate(zip(before, after)) if a != b), min(len(before), len(after)))
        lines = [
            "DEBUG_MODIFIED: tab became modified",
            f"  file: {tab.file_path!r}  read-only: {tab.editor.isReadOnly()}",
            f"  text length before/after: {len(before)}/{len(after)}; first difference at offset {i}",
            f"  before[{i}:{i+40}] = {before[i:i+40]!r}",
            f"  after [{i}:{i+40}] = {after[i:i+40]!r}",
            "  called from:",
        ] + ["    " + ln.rstrip() for ln in traceback.format_stack(limit=12)[:-1]]
        msg = "\n".join(lines)
        self.log(msg)
        print(msg, file=sys.stderr, flush=True)

    def _on_editor_changed(self, tab):
        # contentsChanged fires for FORMAT-only changes too, not just text:
        # a light/dark switch calls the highlighter's rehighlight() on every
        # tab, which re-applies character formats through the document and
        # emits this without a single character changing. Taking the signal
        # at its word marked untouched tabs as modified -- #394, where a
        # read-only BOSL2 file opened from the Windows file association
        # showed "* (ro)" before the user typed anything (the theme settles
        # right after load there, so the retheme lands on a freshly opened
        # tab). Compare the text instead of trusting the signal.
        current = tab.editor.toPlainText()
        if current == getattr(tab, '_last_text', None):
            return
        if not tab.is_modified and os.environ.get("BELFRYSCAD_DEBUG_MODIFIED"):
            self._log_modified_diagnostic(tab)
        tab.is_modified = True
        idx = self._tabs.indexOf(tab)
        if idx >= 0:
            self._sync_tab_label(idx, tab)
        for v in tab.views:
            v._last_revision = v.document().revision()
        if getattr(tab, '_suppress_text_undo', False):
            return
        # The edit's own caret: a split's edit reaches the primary as a copy,
        # which moved the primary's caret to somewhere else.
        cursor_after = _cursor_position(tab.views.active)
        before = getattr(tab, '_last_text', current)
        cursor_before = getattr(tab, '_last_cursor', 0)
        tab._last_text = current
        tab._last_cursor = cursor_after
        if current != before:
            self._stack_for(tab).push(
                _TextEditCmd(tab, tab.editor, before, cursor_before, current, cursor_after)
            )
            if tab.file_path:
                get_document_manager().broadcast_change(tab.file_path, current, tab.editor)
        if tab is self._current_tab():
            self._customizer_pane.set_source(current)

    def _on_customizer_source_changed(self, new_source: str):
        tab = self._current_tab()
        if not tab or tab.editor.toPlainText() == new_source:
            return
        editor = tab.editor
        cursor_pos = editor.textCursor().position()
        editor.setPlainText(new_source)
        cursor = editor.textCursor()
        cursor.setPosition(min(cursor_pos, qt_length(new_source)))
        editor.setTextCursor(cursor)
        self._on_customizer_values_changed()

    def _on_customizer_values_changed(self):
        """A Customizer value, or the source through it, changed: the next
        render is due once editing pauses (or at F6, #397)."""
        tab = self._current_tab()
        if not tab:
            return
        # A render already in flight is now stale (it's computing geometry
        # for source this edit just superseded) -- cancel it right away
        # rather than letting it run to completion for nothing; the
        # debounced render below will start a fresh one once editing
        # actually settles. Same cancel idiom as Escape (keyPressEvent).
        if self._render_cancel is not None and self._render_busy():
            self._render_cancel.set()
            self._set_render_busy(False)
            self.log("Render canceled — Customizer field changed.")
        if not self._customizer_pane.auto_update():
            return          # #397: the render waits for F6
        self._customizer_render_tab = tab
        self._customizer_render_timer.start(self._CUSTOMIZER_RENDER_DELAY_MS)

    def _on_customizer_render_timer(self):
        tab = self._customizer_render_tab
        self._customizer_render_tab = None
        if tab is not None and tab is self._current_tab():
            self._render(tab)

    # ------------------------------------------------------------------
    # File operations
    # ------------------------------------------------------------------

    def _create_and_add_tab(self, path: str, text: str) -> FileTab:
        """Create a fully-connected FileTab for an existing file and add it to the UI."""
        from belfryscad.window.library_manager import _library_dir

        tab = FileTab()
        self._adopt_undo_stack(tab)
        tab.file_path = path
        # Read-only for anything that is not the user's to edit in place:
        # an installed library, or an example inside the application's own
        # resources. Save As still works, which is how you start from one.
        resolved = Path(path).resolve()
        tab.editor.setReadOnly(
            resolved.is_relative_to(_library_dir().resolve())
            or resolved.is_relative_to(examples_dir().resolve()))
        tab._last_text = text
        tab._last_cursor = 0
        tab._suppress_text_undo = False
        tab.editor.setPlainText(text)
        tab.is_modified = False
        tab.editor._last_revision = tab.editor.document().revision()
        tab.editor.document().contentsChanged.connect(
            lambda t=tab: self._on_editor_changed(t)
        )
        self._wire_editor(tab, tab.editor)
        self._apply_preferences_to_tab(
            tab,
            QFont(load_preference("editor/fontFamily"), load_preference("editor/fontSize", int)),
            load_preference("editor/indentSize", int),
            load_preference("editor/showColumnGuide", bool),
            parse_guide_columns(load_preference("editor/columnGuide")),
        )
        self._apply_word_wrap_to_tab(tab)
        get_document_manager().register(path, tab.editor)
        # Replace a lone empty Untitled tab instead of adding alongside it
        if self._tabs.count() == 1:
            old = self._tabs.widget(0)
            if old and not old.file_path and not old.is_modified and not old.editor.toPlainText():
                self._tabs.removeTab(0)
        idx = self._tabs.addTab(tab, tab.tab_label())
        self._tabs.setTabToolTip(idx, tab.tooltip_text())
        self._tabs.setCurrentIndex(idx)
        return tab

    def _choose_files(self, parent=None) -> list[str]:
        # Several at once, one tab each, as OpenSCAD's own Open does (#392).
        paths, _ = QFileDialog.getOpenFileNames(
            parent or self, "Open Files", file_dialog_dir(), "OpenSCAD Files (*.scad);;All Files (*)"
        )
        return paths

    def _open_file(self):
        for path in self._choose_files():
            self.open_file_by_path(path)

    def open_file_by_path(self, path: str, render: bool = True, mode: str = ""):
        """Open a .scad file by path. If already open, switch to its tab.

        `render=False` opens it without rendering, for revealing a file
        rather than working on it -- stepping the selection into a library
        must not replace the geometry the selection belongs to.

        `mode` is the command line's `--render` or `--preview` (#898): once
        the file is open -- or switched to, picking up what changed on disk
        -- it is rendered or previewed, whatever Render a file when it is
        opened says.
        """
        # A file arriving any other way (Finder, a second launch handing its
        # file over) bypasses the startup Welcome window.
        if self._startup_welcome is not None:
            self._startup_welcome.close()
        # Every way of opening a file counts, not just the Open dialog:
        # Recent Files, a double-click in Explorer/Finder and a drop never
        # went through it, so File > Open kept starting in Documents (#690).
        # Not a library revealed by render=False.
        if render:
            remember_file_dir(path)
            if self._demo_recorder is not None:
                self._demo_recorder.note_open(path)
        resolved = str(Path(path).resolve())
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab and tab.file_path and str(Path(tab.file_path).resolve()) == resolved:
                self._tabs.setCurrentIndex(i)
                if mode:
                    self._render_from_command_line(tab, mode)
                elif render:
                    self._show_current_model()
                return
        # Use in-memory text if another window has unsaved changes to this file
        in_memory = get_document_manager().get_current_text(resolved)
        if in_memory is not None:
            text = in_memory
        else:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    text = f.read()
            except OSError as e:
                QMessageBox.critical(self, "Open Error", str(e))
                settings = app_settings()
                recents = settings.value("recentFiles", [], type=list)
                if path in recents:
                    recents.remove(path)
                    settings.setValue("recentFiles", recents)
                    self._rebuild_recent_menu()
                return
        tab = self._create_and_add_tab(path, text)
        # What the file held when last read or written: the automatic reload
        # acts only when the disk moves on from this (see _reload_one).
        tab._disk_text = None if in_memory is not None else text
        self._update_recent_files(path)
        self._refresh_watched_files()
        # Off lets a file that hangs or floods the renderer be opened to fix
        # it -- with it on, reopening such a file just hung again (#554).
        if mode:
            self._render(tab, reframe=True, preview=mode == "preview")
        elif render and load_preference("render/onOpen", bool):
            self._render(tab, reframe=True)      # a new tab from a file

    def _render_from_command_line(self, tab, mode: str):
        """`belfryscad --render FILE` for a file this window already has open:
        typically an external editor that just saved it, then asked for a
        Render. Pick the save up now, and settle what Automatic Reload and
        Preview has queued or would yet notice about this file and what it
        includes -- otherwise that Preview lands after, and replaces, the
        Render just asked for."""
        path = str(tab.file_path)
        self._reload_one(path)
        self._pending_reloads.discard(path)
        for dep, owners in self._dep_owners.items():
            if path in owners:
                self._pending_reloads.discard(dep)
                self._dep_stamps[dep] = self._stamp(dep)
        self._render(tab, preview=mode == "preview")

    def restore_session(self) -> bool:
        """Reopen the files open at the last quit (#880), in their order,
        with the one that was current brought forward. Only that one is
        rendered: a session of slow models should not render them all
        before the window can be used. True if anything was opened."""
        s = app_settings()
        files = [f for f in s.value("session/openFiles", [], type=list) if os.path.isfile(f)]
        if not files:
            return False
        for f in files:
            self.open_file_by_path(f, render=False)
        current = s.value("session/currentFile", "", type=str)
        current = current if current in files else files[-1]
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab and tab.file_path and str(tab.file_path) == current:
                self._tabs.setCurrentIndex(i)
                if load_preference("render/onOpen", bool):
                    self._render(tab, reframe=True)
                break
        return True

    def _save_file(self):
        tab = self._current_tab()
        if not tab:
            return False
        if not tab.file_path:
            return self._save_file_as()
        return self._write_file(tab, tab.file_path)

    def _save_all(self):
        """File ▸ Save All: every modified tab in this window, in tab order.
        An untitled tab is brought forward and asks for a name, as Save
        does; cancelling that (or a failed write) stops the rest, so nothing
        is saved behind a dialog the user just said no to."""
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if not tab or not tab.is_modified:
                continue
            if tab.file_path:
                saved = self._write_file(tab, tab.file_path)
            else:
                self._tabs.setCurrentIndex(i)
                saved = self._save_file_as()
            if not saved:
                return False
        return True

    def _save_file_as(self):
        tab = self._current_tab()
        if not tab:
            return False
        # A bare suggested_name (an example copy, or an AI-proposed script)
        # is resolved against the remembered folder: QFileDialog given a
        # relative name picks its own starting directory, which is not
        # necessarily the one the user thinks they are in.
        start = tab.file_path or getattr(tab, "demo_base", None) or file_dialog_dir()
        if not tab.file_path and tab.suggested_name:
            start = str(Path(start) / tab.suggested_name)
        # Opens on All Files: on *.scad, macOS's save panel hides the
        # extension and saves `notes.txt` as `notes.txt.scad` (#1107). The
        # name's own extension is kept, and a name with none gets .scad.
        path, _ = QFileDialog.getSaveFileName(
            self, "Save File", start,
            "OpenSCAD Files (*.scad);;All Files (*)", "All Files (*)")
        if not path:
            return False
        if not Path(path).suffix:
            path += ".scad"
        # A second tab on one file would overwrite the first's on every save
        # (#1094), so ask for the other tab to be closed instead.
        if get_document_manager().open_elsewhere(path, tab.editor):
            QMessageBox.warning(
                self, "File Already Open",
                f"{os.path.basename(path)} is open in another tab. Close that "
                "tab first, or save under a different name.")
            return False
        return self._write_file(tab, path)

    # ------------------------------------------------------------------
    # Automatic Reload and Render
    # ------------------------------------------------------------------

    def _warning_limit(self) -> int | None:
        """Warnings a render may produce before it is stopped, or None:
        Preferences > Render > Stop rendering after, the one setting for it.
        (Design > Stop on First Warning duplicated it for N=1 and, being
        separate, could stop a render with the preference set to Never, #566.)
        """
        n = load_preference("render/stopAfterWarnings", int)
        return n if n > 0 else None

    @staticmethod
    def _migrate_stop_on_first_warning():
        """Carry the removed Design-menu toggle into the preference once, so a
        render that stopped at the first warning still does -- now visibly,
        in Preferences, where it can be changed."""
        s = app_settings()
        if not s.contains("stopOnFirstWarning"):
            return
        if s.value("stopOnFirstWarning", False, type=bool) and \
                load_preference("render/stopAfterWarnings", int) == 0:
            s.setValue("render/stopAfterWarnings", 1)
        s.remove("stopOnFirstWarning")

    def _set_auto_reload(self, on: bool):
        s = app_settings()
        s.setValue("autoReload", bool(on))
        self._refresh_watched_files()
        self.log("Automatic Reload and Preview is "
                 + ("on: changes made outside BelfrySCAD to open files, or to "
                    "the files they use or include, will be loaded and "
                    "rendered." if on else "off."))

    def _auto_reload_enabled(self) -> bool:
        act = getattr(self, "_act_auto_reload", None)
        return bool(act and act.isChecked())

    def _deps_of(self, tab) -> list[str]:
        """The files `tab` uses, includes or imports, transitively, scanned
        from its EDITOR text -- what renders, so an unsaved new `include`
        counts, as OpenSCAD tracks what it last compiled. Cached while that
        text is unchanged; a changed dependency clears the cache."""
        from belfryscad.scad_deps import scan_dependencies
        text = tab.editor.toPlainText()
        key = hash(text)
        path = tab.file_path or tab.resolve_near or ""        # "": not saved yet
        cached = self._dep_cache.get(path)
        if cached and cached[0] == key:
            return cached[1]
        deps = scan_dependencies(path, text)[1:]     # [0] is the tab's own file
        self._dep_cache[path] = (key, deps)
        return deps

    def _uses(self, tab, other) -> bool:
        """Whether `tab` uses, includes or imports the file of `other`."""
        if tab is None or not other.file_path:
            return False
        path = os.path.realpath(other.file_path)
        return any(os.path.realpath(dep) == path for dep in self._deps_of(tab))

    @staticmethod
    def _stamp(path: str) -> tuple[int, int] | None:
        try:
            st = os.stat(path)
        except OSError:
            return None
        return st.st_mtime_ns, st.st_size

    def _refresh_watched_files(self):
        """Watch exactly the open, saved files and poll what they use or
        include -- no more, no less.

        Called whenever that set can change: open, save, close, after every
        render, and after every reload -- see _service_pending_reloads for
        why the last one matters.
        """
        watcher = getattr(self, "_file_watcher", None)
        if watcher is None:
            return
        want, want_dirs, owners = set(), set(), {}
        # Open files are watched always -- with Automatic Reload off, a change
        # is asked about rather than ignored (#1094); what they include is
        # polled only with it on, since only then does a change do anything.
        auto = self._auto_reload_enabled()
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            path = getattr(tab, "file_path", None) if tab else None
            if not path:
                continue
            if Path(path).is_file():
                want.add(path)
            for dep in (self._deps_of(tab) if auto else ()):
                owners.setdefault(dep, set()).add(path)
            # The containing directory is watched whether or not the
            # file is there right now. A watched file that stops
            # existing is dropped for good and never re-armed when it
            # returns -- and at the moment we notice the deletion the
            # file is gone, so there is nothing to re-add. Watching the
            # directory is what notices it come back.
            parent = str(Path(path).parent)
            if Path(parent).is_dir():
                want_dirs.add(parent)
        self._dep_owners = owners
        # A dependency new to the poll starts from its current stamp: only
        # a change after this point is news.
        self._dep_stamps = {dep: self._dep_stamps[dep] if dep in self._dep_stamps
                            else self._stamp(dep) for dep in owners}
        if owners:
            if not self._dep_poll_timer.isActive():
                self._dep_poll_timer.start()
        else:
            self._dep_poll_timer.stop()
        have = set(watcher.files())
        if have - want:
            watcher.removePaths(list(have - want))
        if want - have:
            watcher.addPaths(list(want - have))
        have_dirs = set(watcher.directories())
        if have_dirs - want_dirs:
            watcher.removePaths(list(have_dirs - want_dirs))
        if want_dirs - have_dirs:
            watcher.addPaths(list(want_dirs - have_dirs))

    def _poll_dependencies(self):
        """Queue every dependency whose (mtime, size) moved since last seen."""
        for dep, old in list(self._dep_stamps.items()):
            new = self._stamp(dep)
            if new != old:
                self._dep_stamps[dep] = new
                self._pending_reloads.add(dep)
                # Restarted per change, so a library rewritten file by file
                # renders once, after the burst -- OpenSCAD's waitAfterReload.
                self._reload_timer.start(200)

    def _on_watched_dir_changed(self, dirpath: str):
        """Something appeared or vanished in a directory holding an open
        file. Queue that file: this is how a delete-and-recreate is seen,
        since the file's own watch does not survive the gap."""
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            path = getattr(tab, "file_path", None) if tab else None
            if path and str(Path(path).parent) == dirpath:
                self._pending_reloads.add(path)
        if self._pending_reloads:
            self._reload_timer.start(200)

    def _on_watched_file_changed(self, path: str):
        self._pending_reloads.add(path)
        # Long enough to coalesce a multi-write save, short enough to feel
        # immediate.
        self._reload_timer.start(200)

    def _service_pending_reloads(self):
        paths, self._pending_reloads = self._pending_reloads, set()
        if not self._auto_reload_enabled():
            # No automatic reload: an open file changed elsewhere is asked
            # about instead of ignored (#1094). Nothing renders.
            for path in sorted(paths):
                self._reload_one(path)
            self._refresh_watched_files()
            return
        rendered = False
        for path in sorted(paths):
            if self._reload_one(path):
                rendered = True
        # A changed library renders the current tab if that tab reaches it.
        # Its own includes may have changed too, so every tab is rescanned.
        current = self._current_tab()
        current_path = getattr(current, "file_path", None)
        changed_deps = [p for p in paths if p in self._dep_owners]
        if changed_deps:
            self._dep_cache.clear()
            for i in range(self._tabs.count()):
                tab = self._tabs.widget(i)
                if any(tab.file_path in self._dep_owners[dep] for dep in changed_deps):
                    tab.previewed = False
            for dep in changed_deps:
                if current_path in self._dep_owners[dep]:
                    self.log(f"{Path(dep).name} changed on disk.")
                    rendered = True
        # Re-arm after the fact. A watched path that stops existing, even
        # for a moment, is dropped and never picked back up on its own --
        # measured: after a delete, QFileSystemWatcher reports the file
        # unwatched and stays silent when it reappears. That covers a
        # delete-and-recreate, and the write-temp-then-rename that several
        # editors save with, which drops the watch on Linux's inotify even
        # though macOS happens to survive it.
        self._refresh_watched_files()
        if rendered:
            self._render(self._current_tab())

    def _reload_one(self, path: str, force: bool = False) -> bool:
        """Reload `path`'s tab from disk. True if anything changed.

        `force` is File > Reload, which the user has already agreed may
        discard unsaved edits; the automatic reload never does."""
        tab = None
        try:
            resolved = str(Path(path).resolve())
        except OSError:
            return False
        for i in range(self._tabs.count()):
            t = self._tabs.widget(i)
            if t and t.file_path and str(Path(t.file_path).resolve()) == resolved:
                tab = t
                break
        if tab is None:
            return False
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            # Deleted, or mid-rename. _refresh_watched_files drops it; the
            # tab keeps what it has rather than being emptied.
            return False

        # Act only on a file that is different from what we last read from
        # or wrote to it. Comparing with the editor instead looped forever:
        # every render writes a temp file beside the source (scad_temp), so
        # the directory watch fires after every render, and text the editor
        # cannot hold exactly (a U+2028 separator becomes a newline) never
        # compared equal -- each check reloaded, rendered, and set off the
        # next.
        if not force and text == getattr(tab, "_disk_text", None):
            return False
        if text == tab.editor.toPlainText():
            tab._disk_text = text
            return False       # our own save, or a touch with no edit

        if not force and (tab.is_modified or not self._auto_reload_enabled()):
            # Never discard unsaved work, nor reload with Automatic Reload
            # off, without asking: the user is the only one who can say which
            # version wins (#1094). Asked once per change on disk, not again
            # after every render -- marked apart from _disk_text, which must
            # keep saying the disk moved on, or Reload and Render would not
            # pick the change up. Kept, it is logged as before.
            if text == getattr(tab, "_warned_disk_text", None):
                return False
            if QApplication.applicationState() != Qt.ApplicationState.ApplicationActive:
                self._deferred_reloads.add(path)
                return False
            tab._warned_disk_text = text
            self._tabs.setCurrentWidget(tab)
            if not self._confirm_external_reload(tab):
                self.log(f"WARNING: {Path(path).name} changed on disk; kept this "
                         f"tab's version. File > Reload picks the change up.")
                return False

        editor = tab.editor
        cursor_pos = editor.textCursor().position()
        scroll = editor.verticalScrollBar().value()
        editor.replace_text(0, len(editor.toPlainText()), text)
        cur = editor.textCursor()
        cur.setPosition(min(cursor_pos, qt_length(text)))
        editor.setTextCursor(cur)
        editor.verticalScrollBar().setValue(scroll)

        tab.is_modified = False
        tab._disk_text = text
        tab.previewed = False       # preview it on the next switch to it
        idx = self._tabs.indexOf(tab)
        if idx >= 0:
            self._sync_tab_label(idx, tab)
        self.log(f"Reloaded {Path(path).name}" + ("." if force else " (changed on disk)."))
        return True

    def _confirm_external_reload(self, tab) -> bool:
        """Ask whether to reload a tab whose file another program changed."""
        lost = (" Your unsaved changes in this tab will be replaced (Undo brings them back)."
                if tab.is_modified else "")
        box = QMessageBox(QMessageBox.Icon.Question, "File Changed",
                          f"{tab.display_name()} was changed by another program.\n\n"
                          f"Reload it?{lost}", parent=self)
        reload_btn = box.addButton("Reload", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("Keep Mine", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(reload_btn)
        box.exec()
        return box.clickedButton() is reload_btn

    def _on_app_state_for_reloads(self, state):
        if state == Qt.ApplicationState.ApplicationActive and self._deferred_reloads:
            self._pending_reloads |= self._deferred_reloads
            self._deferred_reloads = set()
            self._reload_timer.start(0)

    def _reload_current(self):
        """File > Reload (Ctrl+R, as OpenSCAD): the current tab's text from
        disk. Asks first if that would discard unsaved edits -- and even
        then they are one Undo away, since the swap goes through the undo
        stack. Does not render; Design > Reload and Render does both.
        False when nothing was reloaded because there is no file or the
        user kept their edits."""
        tab = self._current_tab()
        if tab is None or not tab.file_path:
            self.statusBar().showMessage("Nothing to reload: this tab has never been saved.", 3000)
            return False
        if tab.is_modified and not self.skip_unsaved_prompts:
            reply = QMessageBox.question(
                self, "Reload",
                f"Discard your unsaved changes to {tab.display_name()} and reload it from disk?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Cancel)
            if reply != QMessageBox.StandardButton.Yes:
                return False
        if not self._reload_one(str(tab.file_path), force=True):
            self.statusBar().showMessage(f"{tab.display_name()} is unchanged on disk.", 3000)
        return True

    def _reload_and_preview(self):
        """Design > Reload and Preview (F4, as OpenSCAD's):
        reload the tab if its file changed on disk since it was last read or
        saved, then preview -- even when nothing reloaded, since what changed
        may be a file it includes (#770). As in OpenSCAD, unsaved edits are
        asked about only when the disk really moved on; otherwise they are
        what renders. (OpenSCAD's F4 then does nothing at all; rendering
        anyway is cheap with the geometry cache, and is what F4 is for.)"""
        tab = self._current_tab()
        if tab is not None and tab.file_path:
            try:
                with open(tab.file_path, "r", encoding="utf-8") as f:
                    changed = f.read() != getattr(tab, "_disk_text", None)
            except OSError:
                changed = False      # gone: render what the tab holds
            if changed and not self._reload_current():
                return
        self._render()

    # ------------------------------------------------------------------
    # Measurement
    # ------------------------------------------------------------------

    _MAX_MEASUREMENTS = 10

    def _clear_viewport(self):
        """Empty the viewport and everything derived from what was in it.

        Used when the geometry on screen stops belonging to anything the
        user can see: a new empty document, or closing the tab the render
        came from. Leaving it up would mean measuring, exporting or
        selecting against a model with no source behind it any more.
        """
        self._keep_view()
        self._bodies = []
        self._geometry = None   # C++-side handle for Export; see _on_render_done
        self._rendered_tab = None
        self.id_to_node = {}
        self._last_csg_tree = None
        try:
            self._viewport.load_geometry([])
        except Exception as e:      # noqa: BLE001 -- never block the action
            self.log(f"WARNING: could not clear the viewport: {e}")
        # Through the viewport, so the transform buttons hide with it.
        self._viewport.set_selection(None)
        if self._measurements:
            self._measurements = []
            self._viewport.set_measurements([])
        self._update_measure_actions_enabled()
        self._viewport.update()

    def _update_measure_actions_enabled(self):
        """Measurement needs something to measure.

        Both toggles are the same actions the Design menu shows, so this
        greys out the menu entries too. If a mode was live when the
        geometry went away -- a render that produced nothing, say -- the
        tool is put down as well, rather than left armed over an empty
        viewport where every click would report a miss.
        """
        has_geometry = bool(getattr(self, "_bodies", None))
        for act in (self._act_measure_distance, self._act_measure_angle,
                    self._act_measure_features):
            act.setEnabled(has_geometry)
        if not has_geometry and self._viewport.measure_mode() is not None:
            self._set_measure_mode(None)

    def _on_measure_action(self):
        """Whichever toggle is now checked decides the mode. Reading the
        state rather than the signal keeps this correct however Qt orders
        the un-check and check of a switch between the two."""
        if self._act_measure_distance.isChecked():
            mode = "distance"
        elif self._act_measure_angle.isChecked():
            mode = "angle"
        elif self._act_measure_features.isChecked():
            mode = "features"
        else:
            mode = None
        self._apply_measure_mode(mode)

    def _set_measure_mode(self, mode):
        """Enter or leave a measurement mode programmatically, keeping the
        toolbar and menu toggles in step."""
        for act, want in ((self._act_measure_distance, mode == "distance"),
                           (self._act_measure_angle, mode == "angle"),
                           (self._act_measure_features, mode == "features")):
            if act.isChecked() != want:
                blocked = act.blockSignals(True)
                act.setChecked(want)
                act.blockSignals(blocked)
        self._apply_measure_mode(mode)

    def _apply_measure_mode(self, mode):
        self._viewport.set_measure_mode(mode)
        if mode is None:
            self.statusBar().clearMessage()

    def _on_measure_progress(self, text: str):
        if text:
            self.statusBar().showMessage(text)
        else:
            self.statusBar().clearMessage()

    def _on_measurement_taken(self, measurement):
        self._measurements.append(measurement)
        # A bounded list: these are a scratch annotation, and a viewport
        # buried under thirty labels is worse than one that forgets.
        del self._measurements[:-self._MAX_MEASUREMENTS]
        self._viewport.set_measurements(self._measurements)
        if measurement.kind == "features":
            self.log("Measurements:\n" + "\n".join(measurement.lines))
            return
        kinds = "/".join(measurement.snaps)
        self.log(f"Measured {measurement.kind}: {measurement.label()}  "
                 f"{measurement.where()}  [snapped to {kinds}]")

    def _on_measurement_dismissed(self, index: int):
        if not (0 <= index < len(self._measurements)):
            return
        gone = self._measurements.pop(index)
        self._viewport.set_measurements(self._measurements)
        self.log(f"Dismissed measurement: {gone.label()}")

    def _clear_measurements(self):
        if not self._measurements:
            return
        self._measurements = []
        self._viewport.set_measurements(self._measurements)
        self.log("Measurements cleared.")

    def _write_file(self, tab, path):
        text = tab.editor.toPlainText()
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as e:
            QMessageBox.critical(self, "Save Error", str(e))
            return False
        tab._disk_text = text
        old_path = tab.file_path
        tab.file_path = path
        tab.is_modified = False
        idx = self._tabs.indexOf(tab)
        if idx >= 0:
            self._sync_tab_label(idx, tab)
        if old_path and old_path != path:
            get_document_manager().unregister(old_path, tab.editor)
        get_document_manager().register(path, tab.editor)
        if tab is self._current_tab():
            self._customizer_pane.set_file_path(path)
        self._update_recent_files(path)
        remember_file_dir(path)
        self._refresh_watched_files()
        # Saving is not rendering (#395). The exception is Automatic Reload
        # and Render: with that on, a save is exactly the on-disk change it
        # exists to pick up, so render now rather than waiting for the
        # watcher to notice our own write.
        if self._auto_reload_enabled():
            self._render(tab)
        return True

    # ------------------------------------------------------------------
    # Recent files
    # ------------------------------------------------------------------

    _MAX_RECENT = 10

    def _update_recent_files(self, path: str):
        settings = app_settings()
        recents = settings.value("recentFiles", [], type=list)
        path = str(Path(path).resolve())
        if path in recents:
            recents.remove(path)
        recents.insert(0, path)
        recents = recents[: self._MAX_RECENT]
        settings.setValue("recentFiles", recents)
        self._rebuild_recent_menu()

    def _rebuild_recent_menu(self):
        self._recent_menu.clear()
        settings = app_settings()
        recents = settings.value("recentFiles", [], type=list)
        if not recents:
            placeholder = QAction("(empty)", self)
            placeholder.setEnabled(False)
            self._recent_menu.addAction(placeholder)
            return
        for path in recents:
            act = QAction(Path(path).name, self)
            act.setToolTip(path)
            act.triggered.connect(lambda checked=False, p=path: self._open_recent(p))
            self._recent_menu.addAction(act)
        self._recent_menu.addSeparator()
        clear_act = QAction("Clear Menu", self)
        clear_act.triggered.connect(self._clear_recent_files)
        self._recent_menu.addAction(clear_act)

    def _open_recent(self, path: str):
        self.open_file_by_path(path)

    #: The Welcome window shown at startup INSTEAD of this one, until it is
    #: dismissed or bypassed; None once this window is showing.
    _startup_welcome = None

    def show_welcome(self, startup: bool = False):
        """Help > Welcome Screen..., or with `startup`, the Welcome window
        shown in place of this one: this window appears only when Welcome
        closes -- by any of its buttons, its close box, or a file opened
        some other way (open_file_by_path closes it)."""
        from belfryscad.window.welcome import WelcomeDialog
        recents = app_settings().value("recentFiles", [], type=list)
        dlg = WelcomeDialog(self, recents, example_categories(), startup=startup)
        if startup:
            self._startup_welcome = dlg
            dlg.finished.connect(self._end_startup_welcome)
        dlg.show()
        return dlg

    def _end_startup_welcome(self, *_):
        if self._startup_welcome is None:
            return
        self._startup_welcome = None
        self.show()
        self.raise_()
        self.activateWindow()

    def _clear_recent_files(self):
        settings = app_settings()
        settings.setValue("recentFiles", [])
        self._rebuild_recent_menu()

    def _default_export_path(self) -> str:
        """Where an export is offered: the script's own $export_name (seeded
        with the source file's basename, and assignable by the script),
        already reduced to filename-safe characters, in the source file's
        own directory when there is one -- so an export lands beside the
        model rather than wherever the process happens to be. Exporting any
        design from the same source folder as the last export starts in the
        folder that export went to (#863, #1018), so a separate output folder
        is chosen once, not once per file -- while a design in another
        project's folder still starts beside itself. An untitled design has
        no folder of its own, so it starts where the last export went (#1097)."""
        tab = self._current_tab()
        if tab is None:
            return ""
        name = tab.export_name or default_export_name(tab.file_path)
        source = str(tab.file_path) if tab.file_path else ""
        last = load_preference("export/lastDir", str)
        # One folder can be spelled many ways -- "/" or "\\", any letter case
        # on Windows, through a link -- so compare what they resolve to (#1097).
        same = lambda f: os.path.normcase(os.path.realpath(os.path.dirname(f)))
        if last and os.path.isdir(last) and (not source or
                same(load_preference("export/lastSource", str)) == same(source)):
            folder = last
        elif tab.file_path:
            folder = os.path.dirname(str(tab.file_path))
        else:
            folder = file_dialog_dir()
        return os.path.join(folder, name)

    def _export_image(self):
        """File > Export as Image: the 3D view as it is now, as a PNG at the
        viewport's size -- OpenSCAD's command of the same name. The CLI's
        `-o out.png` renders headlessly with its own camera and size; this
        saves exactly what is on screen."""
        path, _chosen = QFileDialog.getSaveFileName(
            self, "Export as Image", self._default_export_path() + ".png", "PNG image (*.png)")
        if not path:
            return
        if not path.lower().endswith(".png"):
            path += ".png"
        if self._target_viewport().grabFramebuffer().save(path, "PNG"):
            self.log(f"Exported image to {path}")
        else:
            QMessageBox.warning(self, "Export as Image", f"Could not write {path}.")

    _PANE_WINDOW_FLAGS = (Qt.WindowType.Window | Qt.WindowType.CustomizeWindowHint | Qt.WindowType.WindowTitleHint
                          | Qt.WindowType.WindowMinMaxButtonsHint | Qt.WindowType.WindowCloseButtonHint)

    def _give_window_buttons(self, dock):
        """A floating pane is a Qt tool window, which Windows gives only a
        close button. Make it an ordinary window, with minimize and
        maximize/restore too (#814). Waits for the mouse to come up: the
        pane floats mid-drag, and changing its flags then would end the drag.
        Re-docking resets the flags, and the next float sets them again.
        Not on macOS, where a floating pane is a native utility panel."""
        if sys.platform == "darwin" or not dock.isFloating() or dock.windowFlags() & Qt.WindowType.WindowMinMaxButtonsHint:
            return
        if QApplication.mouseButtons() != Qt.MouseButton.NoButton:
            QTimer.singleShot(100, lambda: self._give_window_buttons(dock))
            return
        hidden = dock.isHidden()
        dock.setWindowFlags(self._PANE_WINDOW_FLAGS)
        # Qt counts only a tool-window dock as part of this window, so the
        # window's shortcuts (Ctrl+F, F2...) stopped working in a pane made
        # an ordinary window. Adding them to the pane makes them its own (#874).
        dock.addActions(self.findChildren(QAction, options=Qt.FindChildOption.FindDirectChildrenOnly))
        if not hidden:
            dock.show()   # setWindowFlags hides a window

    def _dock_all_panes(self):
        """Window > Dock All Panes: every floating pane back where it was docked."""
        for dock in self.findChildren(QDockWidget):
            if dock.isFloating():
                dock.setFloating(False)

    def _quick_export(self):
        """File > Quick Export: ask only for the name, in the format exported
        last and with that format's saved options. The first export of all
        has no format to reuse, so it is a full Export."""
        last = load_preference("export/lastFormat", str)
        if last not in dict((e, f) for f, e in _EXPORT_FORMATS):
            self._export()
            return
        self._export(quick_ext=last)

    def _export(self, quick_ext: str | None = None, rendered: bool = False):
        if not rendered and self._needs_render():
            self._render_then(lambda: self._export(quick_ext, rendered=True))
            return
        bodies = self._bodies
        if not bodies:
            QMessageBox.warning(self, "Export", "No geometry to export. Render first.")
            return

        # 3MF leads, and so is what the dialog first opens on: it is the only
        # format here that carries colour, separate objects and per-triangle
        # colour all at once, which is what the rest of the export pipeline
        # actually produces. STL keeps none of it. (3MF is always available
        # now that it is written directly rather than through lib3mf, which
        # had no wheels for ARM platforms.)
        filters = ";;".join(f for f, _e in _offered_formats())
        # A full Export opens on the format exported last, too (#863).
        last = quick_ext or load_preference("export/lastFormat", str)
        selected = next((f for f, e in _EXPORT_FORMATS if e == last), "")
        path, chosen = QFileDialog.getSaveFileName(
            self, "Quick Export" if quick_ext else "Export", self._default_export_path(), filters, selected
        )
        if not path:
            return

        path, ext = _resolve_export_format(path, chosen)
        if self._geometry is None:
            QMessageBox.warning(self, "Export", "No geometry to export. Render first.")
            return
        # Format options are asked HERE, not in Preferences: the format is
        # only known once the name has been typed and the filter picked, and
        # a setting three menus away from the command that uses it may as
        # well not exist. Nothing is shown for a format with no options.
        # Cancel here cancels the export -- writing a file with settings the
        # user just backed out of would be worse than writing none.
        # Quick Export asks nothing more: the saved options are this
        # format's answers from last time, the defaults the dialog opens on.
        if quick_ext:
            options = saved_values(ext)
        else:
            options = ask_export_options(ext, self, os.path.basename(path))
        if options is None:
            return
        if ext == ".3mf" and not quick_ext:
            global _asked_3mf_this_launch
            _asked_3mf_this_launch = True
        problem = self.write_export(path, ext, options)
        if problem:
            QMessageBox.critical(self, "Export Error", problem)

    def write_export(self, path, ext=None, options=None, remember=True):
        """Write the current Render to `path`: the file's format, with
        `options` or that format's saved ones (Quick Export's). Returns the
        error, or None. `remember` updates the last export's format and
        folder; a demo script's @export leaves them alone."""
        ext = ext or os.path.splitext(path)[1].lower()
        from belfryscad import step_export
        if options is None:
            options = saved_values(ext)
        try:
            # One call: the evaluator owns the split, the colour handling,
            # the mesh repair and the per-format writing, and hands back the
            # problems worth surfacing. Warned rather than refused -- a
            # deliberately open surface is a legitimate export, and blocking
            # a save the user asked for would be worse than saying so.
            # The design's own name, for the PDF page: the writer has no
            # way to know it, and draws it only when asked to.
            tab = self._current_tab()
            design = os.path.basename(str(tab.file_path)) if tab is not None and tab.file_path else ""
            kwargs = export_kwargs(ext, options, design)
            if ext == ".pov":
                # The scene is framed as the viewport is now, so a POV-Ray
                # render shows what was on screen when Export was chosen.
                kwargs["pov_camera"] = exporters.pov_camera(self._viewport_params())
            if ext == ".step":
                progress, kwargs["step_wait"] = self._step_progress()
            try:
                problems = exporters.export_model(path, self._geometry, **kwargs)
            finally:
                if ext == ".step":
                    progress.close()
            for problem in problems:
                self.log(f"WARNING: export: {problem}")
            self.log(f"Exported to {path}")
            if remember:
                save_preferences({"export/lastFormat": ext,
                                  "export/lastDir": os.path.dirname(os.path.abspath(path)),
                                  "export/lastSource": str(tab.file_path) if tab is not None and tab.file_path else ""})
            if self._demo_recorder is not None:
                self._demo_recorder.note_export(path)
        except step_export.Cancelled as e:
            self.log(str(e))
        except Exception as e:
            # Not every export failure is an OSError: SVG refuses a model
            # that is not all 2D, and the evaluator raises EvalError for
            # that. Returned so it reaches the user as the dialog every
            # other export problem gets, instead of a traceback on stderr.
            return str(e)
        return None

    def _step_progress(self):
        """(dialog, step_export's `wait`): a STEP export runs FreeCAD, for a
        second or for minutes, so it says so and can be cancelled."""
        from PySide6.QtWidgets import QProgressDialog
        progress = QProgressDialog("FreeCAD is writing the STEP file…", "Cancel", 0, 0, self)
        progress.setWindowTitle("Export")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(0)
        progress.show()

        def wait():
            QApplication.processEvents()
            return not progress.wasCanceled()
        wait()
        return progress, wait

    def _current_slicer(self):
        """The slicer chosen last time, if it is still there."""
        from belfryscad import slicers
        choice = load_preference("print/slicer", str)
        if choice == "system":
            return slicers.SYSTEM_DEFAULT
        if choice == "custom":
            path = load_preference("print/slicerPath", str)
            return slicers.custom(path) if path and os.path.exists(path) else None
        return next((s for s in slicers.detect() if s.id == choice), None)

    def _choose_slicer(self):
        """Design > Choose Slicer: the slicers found here, the system's
        default app for .3mf, or any other application. Remembered for
        Send to Slicer. Returns the choice, or None if cancelled."""
        from PySide6.QtWidgets import QInputDialog
        from belfryscad import slicers
        options = slicers.detect() + [slicers.SYSTEM_DEFAULT]
        other = "Other Application…"
        names = [s.name for s in options] + [other]
        current = self._current_slicer()
        start = next((i for i, s in enumerate(options) if current and s.path == current.path and s.id == current.id), 0)
        name, ok = QInputDialog.getItem(self, "Choose Slicer", "Send models to:", names, start, False)
        if not ok:
            return None
        if name == other:
            start_dir = "/Applications" if sys.platform == "darwin" else ""
            path, _f = QFileDialog.getOpenFileName(
                self, "Choose Slicer Application", start_dir,
                "Applications (*.app)" if sys.platform == "darwin" else "")
            if not path:
                return None
            chosen = slicers.custom(path)
            save_preferences({"print/slicer": "custom", "print/slicerPath": path})
        else:
            chosen = options[names.index(name)]
            save_preferences({"print/slicer": chosen.id})
        self.statusBar().showMessage(f"Send to Slicer will use {chosen.name}.", 3000)
        return chosen

    def _send_to_slicer(self, rendered: bool = False):
        """Design > Send to Slicer (F8): export the current render as 3MF --
        colour and separate parts, which Orca and Bambu Studio read as
        multi-material -- to a temporary file, and open it in the chosen
        slicer. Asks which slicer the first time."""
        from belfryscad import slicers
        if not rendered and self._needs_render():
            self._render_then(lambda: self._send_to_slicer(rendered=True))
            return
        if not self._bodies or self._geometry is None:
            QMessageBox.warning(self, "Send to Slicer", "No geometry to send. Render first.")
            return
        if all(getattr(b, "flat_preview", False) for b in self._bodies):
            QMessageBox.warning(self, "Send to Slicer",
                                "This model is 2D. A slicer needs a 3D model: extrude it first.")
            return
        slicer = self._current_slicer() or self._choose_slicer()
        if slicer is None:
            return
        # A folder of its own, left behind: the slicer reads the file after
        # this returns, perhaps much later, so there is no moment to delete it.
        name = os.path.basename(self._default_export_path()) or "model"
        # The 3MF questions too, once per launch (#1142): saved answers from
        # weeks ago sent a model out single- or multi-material unasked. The
        # dialog opens on them, so confirming is one key; a 3MF Export this
        # session counts as asking.
        global _asked_3mf_this_launch
        if not _asked_3mf_this_launch:
            if ask_export_options(".3mf", self, name + ".3mf") is None:
                return
            _asked_3mf_this_launch = True
        path = os.path.join(tempfile.mkdtemp(prefix="belfryscad-slicer-"), name + ".3mf")
        tab = self._current_tab()
        design = os.path.basename(str(tab.file_path)) if tab is not None and tab.file_path else ""
        try:
            # The last 3MF export's choices (split pieces, one object per
            # colour), so a send matches what an export would have written.
            for problem in exporters.export_model(path, self._geometry,
                                                   **export_kwargs(".3mf", saved_values(".3mf"), design)):
                self.log(f"WARNING: export: {problem}")
        except Exception as e:
            QMessageBox.critical(self, "Send to Slicer", str(e))
            return
        argv = slicers.launch_command(slicer, path)
        if argv is None:
            ok = QDesktopServices.openUrl(QUrl.fromLocalFile(path))
        else:
            started = QProcess.startDetached(argv[0], argv[1:])
            ok = started[0] if isinstance(started, tuple) else bool(started)
        if ok:
            self.log(f"Sent {name}.3mf to {slicer.name}.")
        else:
            QMessageBox.warning(self, "Send to Slicer",
                                f"Could not start {slicer.name}. Design > Choose Slicer picks another.\n\n{path}")

    def _viewport_params(self) -> dict:
        """Snapshot camera state and animation time as OpenSCAD $vp*/$t special variables."""
        params = {"$t": self._animate_pane.current_t()}
        try:
            cam = self._viewport._renderer.camera
            params.update({
                "$vpt": cam.target.tolist(),
                "$vpr": [
                    ((90.0 - float(cam.elevation)) % 360.0 + 360.0) % 360.0,
                    0.0,
                    ((float(cam.azimuth) - 270.0) % 360.0 + 360.0) % 360.0,
                ],
                "$vpd": float(cam.distance),
                "$vpf": float(cam.fov),
            })
        except Exception:
            pass
        return params

    def _apply_vp_params(self, vp: dict) -> bool:
        """Apply $vp* values from a script evaluation to the camera.

        Returns True if any camera value actually changed, False if the
        script's values matched the current camera state (no-op).
        """
        import math
        import numpy as np
        cam = self._viewport._renderer.camera
        changed = False

        if "$vpt" in vp:
            v = vp["$vpt"]
            if isinstance(v, (list, tuple)) and len(v) == 3:
                new_target = np.array([float(v[0]), float(v[1]), float(v[2])], dtype=np.float32)
                if not np.allclose(cam.target, new_target):
                    cam.target = new_target
                    changed = True

        if "$vpr" in vp:
            v = vp["$vpr"]
            if isinstance(v, (list, tuple)) and len(v) == 3:
                new_elev = (90.0 - float(v[0])) % 360.0
                new_roll = float(v[1]) % 360.0
                new_az   = (float(v[2]) + 270.0) % 360.0
                if (not math.isclose(cam.elevation, new_elev) or not math.isclose(cam.roll, new_roll)
                        or not math.isclose(cam.azimuth, new_az)):
                    cam.elevation = new_elev
                    cam.roll      = new_roll
                    cam.azimuth   = new_az
                    changed = True

        if "$vpd" in vp:
            new_d = float(vp["$vpd"])
            if not math.isclose(cam.distance, new_d):
                cam.distance = max(0.1, new_d)
                changed = True

        if "$vpf" in vp:
            new_f = float(vp["$vpf"])
            if not math.isclose(cam.fov, new_f):
                cam.fov = max(1.0, min(120.0, new_f))
                changed = True

        if changed:
            self._viewport.camera_changed.emit()
            self._viewport.update()
        return changed

    _CAMERA_VIEW = ("azimuth", "elevation", "roll", "distance", "target", "fov")
    #: How many tabs' models are held. ponytail: a count, not a size, so four
    #: huge models are all held; weigh them if memory complaints come in.
    _MAX_MODELS = 4

    def _keep_view(self):
        """Note how the user left the model on screen, for its tab."""
        tab = self._rendered_tab
        if tab is None or tab.model is None:
            return
        vp = self._viewport
        cam = vp._renderer.camera
        tab.model.camera = {k: copy.copy(getattr(cam, k)) for k in self._CAMERA_VIEW}
        tab.model.bounds = (vp._last_bb_min, vp._last_bb_max)
        tab.model.measurements = self._measurements

    def _restore_camera(self, model):
        for k, v in (model.camera or {}).items():
            setattr(self._viewport._renderer.camera, k, copy.copy(v))

    def _hold_model(self, tab):
        """`tab`'s model is the latest; drop the oldest beyond the limit."""
        self._model_tabs = [t for t in self._model_tabs if t is not tab] + [tab]
        while len(self._model_tabs) > self._MAX_MODELS:
            self._drop_model(self._model_tabs[0])

    def _drop_model(self, tab):
        self._model_tabs = [t for t in self._model_tabs if t is not tab]
        tab.model = None
        tab.previewed = False

    def _show_current_model(self, just_rendered=False):
        """The user switched tabs: show the current one's model (#1292), as
        it was left, previewing it if it never was or its file has changed.
        A tab whose preview drew nothing, a library say, gets an empty view,
        unless the model on screen uses it: that is what its code is for."""
        tab = self._current_tab()
        if (tab is None or self._debug_session is not None or self._after_render is not None
                or self._animate_pane.is_playing()):
            return
        self._show_when_done = tab if self._render_jobs else None
        if tab is not self._rendered_tab and tab.model is not None:
            self._show_model(tab)
        if self._render_jobs:
            return
        if tab.previewed:
            if (tab.model is None and self._bodies and tab is not self._rendered_tab
                    and not self._uses(self._rendered_tab, tab)):
                self._clear_viewport()
                if not just_rendered:       # which said so itself
                    self.log("Nothing to show: the last preview of this tab drew nothing.")
            return
        # Only what a file opening would preview: not a demo script or a
        # .scadtest, nor anything with that preference off (#554).
        if not tab.editor.toPlainText().strip():
            self._render(tab)               # which clears the viewport
        elif (load_preference("render/onOpen", bool) and not getattr(tab, "is_demo", False)
                and str(tab.file_path or ".scad").lower().endswith(".scad")):
            self._switch_render_id = self._render_id + 1
            self._render(tab, reframe=tab.model is None)
            self._show_when_done = tab      # it may draw nothing

    def _show_model(self, tab):
        self._keep_view()
        model = tab.model
        self._rendered_tab = tab
        self.id_to_node = model.id_to_node
        self._geometry = model.geometry
        self._geometry_is_preview = model.is_preview
        self._last_csg_tree = model.csg_tree
        self._gizmo_followup = None
        self._bodies = model.bodies
        self._viewport.load_geometry(model.bodies)
        self._viewport.set_selection(None)
        self._restore_camera(model)
        if model.bounds is not None and model.bounds[0] is not None:
            self._viewport.frame_scene(*model.bounds, reframe=False)
        self._measurements = model.measurements
        self._viewport.set_measurements(self._measurements)
        self._update_measure_actions_enabled()
        self._hold_model(tab)

    def _needs_render(self) -> bool:
        """Whether Export has to render first: nothing is rendered, or what
        is on screen is a Preview, whose `$preview` branches and `#`/`%`
        objects must never reach a file."""
        return self._geometry is None or self._geometry_is_preview

    def _render_then(self, then):
        """Render (not Preview) the current tab, then call `then` once the
        result lands. Rendering runs on a worker thread, so Export used to
        start one and immediately find nothing to write."""
        before = self._render_id
        self._render(preview=False)
        if self._render_id != before:      # an empty tab starts nothing
            self._after_render = (self._render_id, then)
        else:
            then()

    def _render(self, tab=None, profile: bool = False, reframe: bool = False, preview: bool = True):
        """`preview` is OpenSCAD's F5 against its F6: `$preview` is true and
        `#`/`%` objects are shown. Every automatic render is a Preview; a
        Render is asked for, or made by Export (#884).

        `reframe` fits the camera to the result when it lands.

        Only a tab newly loaded from a file asks for it. Re-fitting after
        every render fought the user: any edit-and-re-render threw away the
        angle and zoom they had just set up, and on a model that grows or
        shrinks as a parameter changes the view jumped on every render.
        """
        if not isinstance(tab, QWidget):
            tab = self._current_tab()
        if not tab:
            return
        by_switch = self._switch_render_id == self._render_id + 1
        if self._demo_recorder is not None and not by_switch:
            self._demo_recorder.note_render(preview)
        if self._render_busy() and not self._render_cancel.is_set():
            # Cut short by this one, not by the user: its tab still wants a
            # preview, on the next switch to it.
            cut = self._render_jobs[-1][1]
            if not cut._landed:
                cut._file_tab.previewed = False
        source = tab.editor.toPlainText()
        if not source.strip():
            # Nothing to draw, so draw nothing, as OpenSCAD does (#1108:
            # File > New was the only other way to clear the viewport).
            self._render_id += 1        # nor a render still in flight
            self._clear_viewport()
            return
        # What this text uses or includes is what Automatic Reload should
        # now watch -- an `include` typed since the last save counts, as
        # OpenSCAD watches what it last compiled. Cached while the text is.
        self._refresh_watched_files()

        # Cancel any in-progress render (cooperative: worker checks the event between steps)
        if self._render_cancel is not None:
            self._render_cancel.set()

        self._render_id += 1
        render_id = self._render_id
        self._render_is_preview = preview
        tab.previewed = True
        self._keep_view()
        # Recorded by id rather than as a plain flag: renders overlap (an
        # animation frame can start before the last one finished), and only
        # the render that asked for it should move the camera.
        if reframe:
            self._reframe_render_id = render_id
        tab.editor.clear_errors()
        self._console.clear()
        if self._measurements and not by_switch:
            # After the console clear, or the note is wiped by it. Anchored
            # to world points on the geometry being replaced: a measurement
            # that survived would keep drawing a confident number against a
            # model that no longer has those corners.
            self._measurements = []
            self._viewport.set_measurements([])
            self.log("Measurements cleared by the render.")
        self._save_backup(tab, source)
        # Deliberately NOT self._viewport.load_geometry([]) here -- the
        # previous render's geometry stays visible (with the busy overlay on
        # top) until this one's new geometry is ready to replace it, in
        # _on_render_done. Matches CLAUDE.md's own "display last valid
        # geometry while code is invalid" requirement, which clearing here
        # violated for the whole render duration, not just error cases --
        # most visible during animation playback on a slow model, where the
        # viewport was empty for seconds at a time between frames.
        self.log("Previewing…" if preview else "Rendering…")

        cancel = _RenderCancel()
        self._render_cancel = cancel
        self._set_render_busy(True)

        params = dict(self._viewport_params(), **{"$preview": preview})
        worker = _RenderWorker(source, tab.file_path, cancel, params, manifold_cache=self._csg_cache,
                               max_warnings=self._warning_limit(), profile=profile,
                               keep_minuend_color=load_preference("viewport/keepMinuendColor", bool),
                               near=tab.resolve_near,
                               appended=overrides.assignments(tab.customizer_overrides))
        callback = _RenderCallback(self, tab, render_id, parent=self)
        thread = QThread(self)
        thread.setStackSize(EVAL_STACK_BYTES)
        worker.moveToThread(thread)

        # Animation playback can start a new render before the previous one's
        # thread has finished (or even started); keep every in-flight
        # worker/callback/thread alive until its thread.finished fires, so
        # Qt never tries to invoke a slot on an object Python has already GC'd.
        job = (worker, callback, thread)
        self._render_jobs.append(job)

        def _cleanup_job(job=job):
            if job in self._render_jobs:
                self._render_jobs.remove(job)
            # Deleted here, after the job is off the list -- never by a
            # connection of its own to thread.finished. With two, deleteLater
            # sometimes ran first and Qt dropped this call along with the
            # thread, leaving a job that made every animation frame wait
            # forever while F5/F6 still worked (#1038): up to 132 jobs in
            # 3,000 were lost that way in a stress test on macOS, none in
            # this order.
            job[2].deleteLater()
            if not self._render_jobs:
                # The render's evaluator is gone; give what it freed back to
                # the OS rather than holding the session's high-water mark.
                release_free_memory()
                # Only now is it safe to start another render (see
                # AnimatePane.render_busy_check/resume_deferred_advance's own
                # doc comments) -- resume a step deferred by animation
                # playback while this one was in flight, if any.
                self._animate_pane.resume_deferred_advance()
                self._show_after_render(job[1]._file_tab)

        # callback lives in the main thread; Qt auto-uses QueuedConnection for all
        # of these cross-thread connections, so all slots run on the main thread.
        thread.started.connect(worker.run)
        worker.logged.connect(callback.on_logged)
        worker.logged_batch.connect(callback.on_logged_batch)
        worker.repeat_counts.connect(callback.on_repeat_counts)
        worker.parse_errored.connect(callback.on_parse_errored)
        worker.tmp_path_ready.connect(callback.on_tmp_path)
        worker.ast_ready.connect(callback.on_ast_ready)
        worker.finished.connect(callback.on_finished)
        worker.done.connect(callback.on_done)
        worker.done.connect(thread.quit)
        thread.finished.connect(_cleanup_job)

        thread.start()

    def _on_animate_frame(self, t: float):
        if self._animate_pane.is_dumping():
            self._dump_frame = self._animate_pane.current_step()
        self._render()

    def _on_dump_started(self):
        # Asked on every dump, starting in the last one's folder, so the
        # folder can be changed (#938). Never Qt's own fallback, the cwd:
        # System32 for a Windows Start-menu launch. See file_dialog_dir.
        self._dump_frame = None
        start = self._dump_dir
        if start is None:
            tab = self._current_tab()
            start = (os.path.dirname(tab.file_path) if tab and tab.file_path
                     else file_dialog_dir())
        path = QFileDialog.getExistingDirectory(self, "Dump Animation Frames To", start)
        if not path:
            self._animate_pane.cancel_dump()
            return
        self._dump_dir = path
        self.log(f"Dumping animation frames to {self._dump_dir}")

    def _on_dump_finished(self, complete: bool):
        self.log("Animation frame dump complete." if complete
                 else "Animation frame dump stopped.")

    _wait_cursor = False

    def _set_render_busy(self, busy: bool):
        self._viewport.set_render_busy(busy)
        # Not while an animation plays: it renders without a break, so the
        # wait cursor never left, even over the controls to stop it (#922).
        # A flag rather than Qt's cursor stack, which overlapping renders
        # and a cancel (which clears busy early) left unbalanced.
        want = busy and not self._animate_pane.is_playing()
        if want != self._wait_cursor:
            self._wait_cursor = want
            if want:
                QApplication.setOverrideCursor(cursors.shape(Qt.CursorShape.WaitCursor))
            else:
                QApplication.restoreOverrideCursor()

    def _on_render_done(self, file_tab, bodies, id_to_node, elapsed_ms: float, render_id: int,
                        final_vp: dict | None = None, csg_tree: list | None = None, profile_result=None,
                        geometry=None, export_name=None):
        if render_id != self._render_id:
            return  # superseded by a later render; discard
        if not bodies and render_id == self._switch_render_id:
            return  # a library, say: see _show_current_model, which is next
        # The script's final $export_name, already sanitised, kept per tab
        # so switching tabs offers the right default.
        if export_name:
            file_tab.export_name = export_name

        if file_tab is not self._rendered_tab:
            self._keep_view()
            if file_tab.model is not None:
                self._restore_camera(file_tab.model)
            if self._measurements:          # of the model being replaced
                self._measurements = []
                self._viewport.set_measurements([])
        self._rendered_tab = file_tab
        self.id_to_node = id_to_node
        self._gizmo_followup = None
        # Stored only past the render_id guard above, so a superseded render
        # can never leave its geometry behind for Export to write -- the
        # handle has to stay in step with self._bodies, which is what the
        # viewport is showing.
        self._geometry = geometry
        self._geometry_is_preview = self._render_is_preview
        if not self._render_is_preview:
            # A `%` object vanishing on F6 reads as a bug (#1031); OpenSCAD
            # hides it too, but says nothing.
            if any(b.role == "background" for b in bodies):
                self.log("Objects with the % modifier are hidden in Render. "
                         "Use Preview (F5) to see them.")
            bodies = as_rendered(bodies)
        self._drop_model(file_tab)
        file_tab.previewed = True
        if bodies and self._tabs.indexOf(file_tab) >= 0:    # not closed meanwhile
            file_tab.model = _TabModel(bodies, id_to_node, geometry, self._geometry_is_preview, csg_tree)
            self._hold_model(file_tab)
        self._last_csg_tree = csg_tree
        self._last_profile_result = profile_result
        if profile_result is not None:
            if getattr(self, "_suppress_profile_report", False):
                self._suppress_profile_report = False
                self.log("Profiling data collected — Design > Show Profile "
                         "Report… to see it in full.")
            else:
                self._show_profile_report()
        try:
            self._viewport.load_geometry(bodies)
        except Exception as e:
            import traceback
            self.log(f"GPU upload error: {e}\n{traceback.format_exc()}")
            return

        self._bodies = bodies
        # AFTER load_geometry, which ends with `self.selected_id = None`
        # (SceneRenderer). Re-selecting before it drew the gizmo for an
        # instant and then had it wiped -- a nudge looked like it selected
        # and deselected itself, with the arrows flickering in between.
        self._apply_pending_reselect(render_id)
        self._update_measure_actions_enabled()

        # If the script set $vp* variables, apply them to the camera and skip auto-fit.
        script_moved_camera = bool(final_vp) and self._apply_vp_params(final_vp)

        try:
            import numpy as np
            mins, maxs = [], []
            for b in bodies:
                if b.body.is_empty():
                    continue
                v = np.asarray(b.body.to_mesh().vert_properties[:, :3])
                mins.append(v.min(axis=0))
                maxs.append(v.max(axis=0))
            if mins:
                bb_min = np.min(mins, axis=0).astype(np.float32)
                bb_max = np.max(maxs, axis=0).astype(np.float32)
                # Skip auto-fit if the script explicitly positioned the camera,
                # or if animation playback is active.
                # The bounds are always cached, so View All can use them
                # later; only a render that asked to be framed moves the
                # camera now.
                wants_frame = (self._reframe_render_id == render_id
                               and not script_moved_camera
                               and not self._animate_pane.is_playing())
                self._viewport.frame_scene(bb_min, bb_max, reframe=wants_frame)
                # Timestamped so a reader can tell one render's output from
                # the last one's. The AI tools rely on this: the console is
                # otherwise identical whether a render just landed or the
                # text is left over from before the change.
                self.log(f"Rendered successfully at {time.strftime('%H:%M:%S')} "
                         f"in {elapsed_ms / 1000:.3f} seconds.")
                self.log(
                    "Bounds:\n"
                    f"      [{bb_min[0]:.2f}, {bb_min[1]:.2f}, {bb_min[2]:.2f}]\n"
                    f"      [{bb_max[0]:.2f}, {bb_max[1]:.2f}, {bb_max[2]:.2f}]"
                )
        except Exception as e:
            import traceback
            self.log(f"Post-render error: {e}\n{traceback.format_exc()}")

        then = self._after_render
        if then is not None and then[0] == render_id:
            self._after_render = None
            QTimer.singleShot(0, then[1])   # after this slot: it may open a dialog

    def _on_render_thread_done(self, file_tab):
        """Called once the render worker thread has fully finished.

        Dumping is paced from here (rather than from _on_render_done, which
        runs while the worker thread is still tearing down) so the next
        frame's worker thread never starts while the previous one is still
        touching the parser — see AnimatePane.play()/advance_frame().
        """
        # Release any AI follow-up that was waiting on a render: by now the
        # geometry is loaded, so the viewport grab and the measurements it
        # takes will reflect this render.
        self._ai_chat_pane.on_render_finished()

        if (self._animate_pane.is_dumping() and self._dump_dir
                and self._dump_frame is not None):
            try:
                frame, self._dump_frame = self._dump_frame, None
                image = self._viewport.grabFramebuffer()
                filename = f"frame{frame:04d}.png"
                image.save(str(Path(self._dump_dir) / filename))
                self.log(f"Dumped {filename}")
            except Exception as e:
                self.log(f"Frame dump error: {e}")
            self._animate_pane.advance_frame()

    def _show_after_render(self, rendered):
        """Show the tab the user switched to while this render ran, unless
        they have moved on or another render has started."""
        tab, self._show_when_done = self._show_when_done, None
        if tab is not None and tab is self._current_tab():
            self._show_current_model(just_rendered=tab is rendered)

    def _check_validity(self):
        """Design > Check Validity: the AI's geometry check, to the console.
        More than OpenSCAD's one "Valid: yes/no" line -- each part, and the
        merged mesh an export would write, with what is wrong."""
        self.log(self._geometry_check()
                 or "Nothing to validate! Try building first (press F6).")

    def _dump_csg_tree(self):
        """Print the resolved+generated CSG tree from the last successful
        render to the console — a debugging aid for inspecting the tree
        structure (kind/params/body counts) without a debug session."""
        if not self._last_csg_tree:
            self.log("No CSG tree available — render first.")
            return
        from openscad_cpp_evaluator import format_csg_tree
        self.log(format_csg_tree(self._last_csg_tree))

    # ------------------------------------------------------------------
    # Coverage (see docs/editor.md, "Coverage")
    # ------------------------------------------------------------------

    def _set_coverage(self, report):
        """A new CoverageReport arrived from a test run -- the only source
        there is. Replaces the old one and repaints every open tab."""
        self._coverage = report
        total = report.total()
        self.log(f"Coverage: {total.percent:.1f}% of {total.spans} spans "
                 f"({total.statements_hit}/{total.statements} statements, "
                 f"{total.branches_hit}/{total.branches} branches, "
                 f"{total.bodies_hit}/{total.bodies} bodies) over {len(report.files())} files — "
                 f"Report… in the Testing pane for the gaps.")
        self._apply_coverage_overlays()

    def _coverage_spans_for_tab(self, tab) -> list:
        """The report's spans that belong to this tab's document. A rendered
        tab's own top-level code reports under the temp copy the worker
        parsed (tab._last_parse_path); a library opened in a tab reports
        under its real path."""
        if self._coverage is None:
            return []
        # realpath, matching CoverageReport.merge_spans: a library reached
        # through libshim's symlinked name must match the tab that has the
        # real file open.
        origins = set()
        if getattr(tab, "_last_parse_path", None):
            origins.add(os.path.realpath(tab._last_parse_path))
        if tab.file_path:
            origins.add(os.path.realpath(tab.file_path))
        return [s for s in self._coverage.spans.values()
                if os.path.realpath(s["origin"]) in origins]

    def _apply_coverage_overlays(self, only_tab=None):
        from belfryscad.window.preferences import load_preference
        show = self._testing_pane.overlay_enabled() and self._coverage is not None
        tint = load_preference("coverage/tintCovered", type_=bool)
        tabs = [only_tab] if only_tab is not None else [self._tabs.widget(i) for i in range(self._tabs.count())]
        for tab in tabs:
            if tab is None:
                continue
            spans = self._coverage_spans_for_tab(tab) if show else []
            if spans:
                tab.editor.set_coverage(spans, tint_covered=tint,
                                        to_char=self._coverage_offset_map(tab))
            else:
                tab.editor.clear_coverage()

    def _coverage_offset_map(self, tab):
        """Byte->character mapping for this tab's spans, from the bytes the
        evaluator actually parsed. OpenSCAD source is UTF-8, so a comment
        with an em dash in it is enough to put every tint below it out of
        place; see coverage.document_offset_map."""
        from belfryscad.coverage import document_offset_map
        path = tab.file_path or getattr(tab, "_last_parse_path", None)
        if path:
            try:
                return document_offset_map(Path(path).read_bytes())
            except OSError:
                pass    # temp copy already unlinked; the buffer is the same text
        return document_offset_map(tab.editor.toPlainText().encode("utf-8"))

    def _show_coverage_report(self):
        if self._coverage is None:
            self.log("No coverage yet — run tests with Collect coverage ticked.")
            return
        from belfryscad.window.coverage_report import CoverageReportDialog
        from belfryscad.window.library_manager import _library_dir
        CoverageReportDialog(self._coverage, base=str(_library_dir()), parent=self).show()

    # ------------------------------------------------------------------
    # Testing pane
    # ------------------------------------------------------------------

    def _open_testing_pane(self, directory=None):
        """Design > Run Tests…: pick a directory of .scadtest files and show
        the Testing pane for it. `directory` is only passed by tests, to skip
        the dialog."""
        from belfryscad.window.testing import find_test_files
        if directory is None:
            directory = QFileDialog.getExistingDirectory(
                self, "Choose a directory of .scadtest files",
                self._testing_pane.directory() or file_dialog_dir())
        if not directory:
            return
        files = find_test_files(directory)
        self._testing_pane.set_directory(directory, files)
        self._testing_dock.show()
        self._testing_dock.raise_()
        if not files:
            self.log(f"No .scadtest files under {directory}")

    def _read_suite(self, path: str):
        """(text, tests) for a .scadtest, or (None, None) after complaining."""
        from belfryscad.scadtest import parse_scadtest_file
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
            return text, parse_scadtest_file(path)
        except (OSError, ValueError) as e:
            QMessageBox.critical(self, "Test", f"Could not read {os.path.basename(path)}:\n{e}")
            return None, None

    def _edit_test(self, path: str, test_name: str):
        """Edit one test in place, splicing the result back into the file."""
        from belfryscad.scadtest import (delete_test_block, format_test_block,
                                         replace_test_block)
        from belfryscad.window.test_editor import TestEditDialog
        text, tests = self._read_suite(path)
        if text is None:
            return
        existing = next((t for t in tests if t.name == test_name), None)
        if existing is None:
            self.log(f"{test_name!r} is no longer in {os.path.basename(path)} — re-run to refresh.")
            return
        dialog = TestEditDialog(existing, existing_names=[t.name for t in tests], parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        edited = dialog.result_test()
        # A rename has to delete the old block first: replace_test_block
        # appends when it cannot find the name, so it would leave both.
        if existing.name != edited.name:
            text = delete_test_block(text, existing.name)
        new_text = replace_test_block(text, edited.name, format_test_block(edited))
        if not self._write_test_file(path, new_text):
            return
        self.log(f"Updated test {edited.name!r} in {os.path.basename(path)}")
        self._open_testing_pane(directory=self._testing_pane.directory())

    def _add_test(self, path: str, anchor=None, position: str = "end"):
        """New test in `path`: at the end, or either side of `anchor`."""
        from belfryscad.scadtest import format_test_block, insert_test_block, replace_test_block
        from belfryscad.window.test_editor import TestEditDialog
        text, tests = self._read_suite(path)
        if text is None:
            return
        dialog = TestEditDialog(None, existing_names=[t.name for t in tests], parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        added = dialog.result_test()
        block = format_test_block(added)
        if position in ("before", "after") and anchor:
            new_text = insert_test_block(text, block, anchor, after=(position == "after"))
        else:
            new_text = replace_test_block(text, added.name, block)
        if not self._write_test_file(path, new_text):
            return
        self.log(f"Added test {added.name!r} to {os.path.basename(path)}")
        self._open_testing_pane(directory=self._testing_pane.directory())

    def _delete_test(self, path: str, test_name: str):
        """Remove one `[[test]]` block. Confirmed first: it rewrites a file
        on disk, and the tree row it was picked from may be stale."""
        from belfryscad.scadtest import delete_test_block
        try:
            with open(path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError as e:
            QMessageBox.critical(self, "Test", f"Could not read {os.path.basename(path)}:\n{e}")
            return
        new_text = delete_test_block(text, test_name)
        if new_text == text:
            self.log(f"{test_name!r} is no longer in {os.path.basename(path)} — re-run to refresh.")
            return
        if QMessageBox.question(
                self, "Delete Test",
                f"Delete {test_name!r} from {os.path.basename(path)}?",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No) != QMessageBox.StandardButton.Yes:
            return
        if not self._write_test_file(path, new_text):
            return
        self.log(f"Deleted test {test_name!r} from {os.path.basename(path)}")
        self._open_testing_pane(directory=self._testing_pane.directory())

    def _new_test_file(self):
        """Create an empty .scadtest in the tests directory."""
        from belfryscad.scadtest import new_scadtest_text
        directory = self._testing_pane.directory()
        if not directory:
            return
        path, _ = QFileDialog.getSaveFileName(
            self, "New Test File", os.path.join(directory, "untitled.scadtest"),
            "OpenSCAD tests (*.scadtest)")
        if not path:
            return
        if not path.endswith(".scadtest"):
            path += ".scadtest"
        if os.path.exists(path):
            QMessageBox.warning(self, "New Test File",
                                f"{os.path.basename(path)} already exists.")
            return
        if not self._write_test_file(path, new_scadtest_text(os.path.basename(path))):
            return
        self.log(f"Created {os.path.basename(path)}")
        self._open_testing_pane(directory=directory)
        self._add_test(path)             # a file with no tests in it is not useful

    def _write_test_file(self, path: str, text: str) -> bool:
        """Write a .scadtest, keeping any open tab of it in step."""
        try:
            with open(path, "w", encoding="utf-8") as f:
                f.write(text)
        except OSError as e:
            QMessageBox.critical(self, "Test", f"Could not write {os.path.basename(path)}:\n{e}")
            return False
        resolved = str(Path(path).resolve())
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab and tab.file_path and str(Path(tab.file_path).resolve()) == resolved:
                tab.editor.setPlainText(text)
                tab.is_modified = False
                self._sync_tab_label(i, tab)
        return True

    def _run_tests(self, files=None):
        """Run (or cancel) tests on a worker thread. `files` runs just those
        suites -- Run Tests in this File -- otherwise the whole directory."""
        from belfryscad.window.testing import TestRunWorker, find_test_files
        if self._testing_pane.is_running():
            worker, _thread = self._test_run_job
            worker.cancel()
            return
        directory = self._testing_pane.directory()
        if not directory:
            return
        files = list(files) if files else find_test_files(directory)
        if not files:
            self.log(f"No .scadtest files under {directory}")
            return
        coverage = self._testing_pane.coverage_enabled()
        # Refresh with EVERY suite, not just the ones about to run: Run Tests
        # in this File passes one, and listing only that would drop the rest
        # of the directory out of the tree.
        self._testing_pane.set_directory(directory, find_test_files(directory))
        self._testing_pane.set_running(True)
        self.log(f"Running {len(files)} test file(s)"
                 + (" with coverage…" if coverage else "…"))
        worker = TestRunWorker(files, coverage=coverage)
        thread = QThread(self)
        thread.setStackSize(EVAL_STACK_BYTES)
        worker.moveToThread(thread)
        worker.logged.connect(self.log)
        # A bound method, NOT a lambda: a plain Python callable has no thread
        # affinity, so Qt connects it DIRECTLY and the slot runs on the worker
        # thread -- which here means touching the tree from off the GUI thread
        # ("QBasicTimer::start: Timers cannot be started from another thread",
        # and worse if it ever raced a repaint).
        worker.file_done.connect(self._on_test_file_done, Qt.ConnectionType.QueuedConnection)
        worker.finished.connect(self._on_tests_finished)
        worker.done.connect(thread.quit)
        thread.finished.connect(worker.deleteLater)
        thread.finished.connect(thread.deleteLater)
        thread.started.connect(worker.run)
        self._test_run_job = (worker, thread)   # keep both alive until done
        thread.start()

    def _on_test_file_done(self, result):
        self._testing_pane.add_file_result(result, self._testing_pane.directory())

    def _on_tests_finished(self, report):
        self._testing_pane.set_running(False)
        self._testing_pane.set_totals(report.total().percent if report is not None else None)
        if report is not None:
            self._set_coverage(report)

    def _show_profile_report(self):
        """Open a sortable per-call-site profiling report from the last
        "Render with Profiling" run."""
        if not self._last_profile_result:
            self.log("No profile available — use Render with Profiling first.")
            return
        from belfryscad.window.data_viewer_profile import ProfileViewer
        from belfryscad.window.library_manager import _library_dir
        viewer = ProfileViewer(self._last_profile_result, parent=self,
                                path_labels=self._path_labels,
                                trim_prefix=str(_library_dir()))
        viewer.navigate_requested.connect(self._on_debug_frame_selected)
        viewer.show()

    def _flush_caches(self):
        """Discard each tab's pre-calculated AST scope/node table and the
        incremental Manifold rebuild cache. (The old parser's separate AST
        cache doesn't exist under the C++ backend -- it parses fresh from
        the file on every call, nothing to flush there anymore.)"""
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab:
                tab.root_scope = None
        self.id_to_node = {}
        self._csg_cache.clear()
        self.log("Flushed AST caches — render or debug to rebuild.")

    def _write_diagnostic_report(self):
        from belfryscad.main import write_state_dump
        path = write_state_dump(QApplication.instance(), "Diagnostic report")
        if path is None:
            QMessageBox.warning(self, "Diagnostic Report",
                                "There is no crash log to write the report to.")
            return
        self.log(f"Diagnostic report added to {path}")
        box = QMessageBox(QMessageBox.Icon.Information, "Diagnostic Report",
                          f"The report was added to the end of\n{path}\n\n"
                          "Please attach that file to your issue.", parent=self)
        show = box.addButton("Show Folder", QMessageBox.ButtonRole.ActionRole)
        box.addButton(QMessageBox.StandardButton.Close)
        box.exec()
        if box.clickedButton() is show:
            QDesktopServices.openUrl(QUrl.fromLocalFile(os.path.dirname(path)))

    def _show_library_folder(self):
        from belfryscad.window.library_manager import show_library_folder
        self.log(f"Library folder: {show_library_folder()}")

    def _show_library_info(self):
        from belfryscad.window.library_manager import show_library_info
        tab = self._current_tab()
        path = tab.file_path if tab is not None else None
        show_library_info(self, Path(path).parent if path else None)

    def _open_library_manager(self):
        from belfryscad.window.library_manager import LibraryManagerWindow
        if not hasattr(self, '_library_manager') or self._library_manager is None:
            self._library_manager = LibraryManagerWindow(parent=self)
            self._library_manager.destroyed.connect(lambda: setattr(self, '_library_manager', None))
        self._library_manager.show()
        self._library_manager.raise_()
        self._library_manager.activateWindow()

    def _populate_examples_menu(self):
        """One submenu per category, from the bundled manifest.

        Built on demand like the other menus, though nothing here changes
        at runtime -- it keeps the cost off startup and puts the failure,
        if the manifest is ever missing, in front of whoever opened the
        menu rather than in a traceback at launch.
        """
        menu = self._examples_menu
        menu.clear()
        categories = example_categories()
        for category, paths in categories:
            sub = menu.addMenu(category)
            for path in paths:
                act = sub.addAction(path.stem.replace("_", " "))
                act.setStatusTip(str(path))
                act.triggered.connect(
                    lambda checked=False, p=str(path): self._open_example(p))
        if not categories:
            act = menu.addAction("(No examples installed)")
            act.setEnabled(False)

    def _open_example(self, path: str):
        """Open an example as a COPY in a new untitled buffer.

        Not open_file_by_path: that would open the file inside the
        application bundle, which _create_and_add_tab marks read-only, so
        the first thing anyone wanting to tinker had to do was Save As.
        An example is a starting point, so it arrives already editable and
        already detached from the installed original -- which also means a
        stray Save can never write back into the app's own resources.

        The buffer keeps the example's filename as its suggested name, so
        Save/Save As offers `gyroid.scad` in the working directory rather
        than an untitled blank (see _save_file_as).
        """
        try:
            text = Path(path).read_text(encoding="utf-8")
        except OSError as e:
            QMessageBox.critical(self, "Open Error", str(e))
            return
        tab = self._new_document()
        tab.suggested_name = Path(path).name
        tab.resolve_near = example_resolve_path(path)
        tab.editor.setPlainText(text)
        # setPlainText fires contentsChanged, so clear the flag after it:
        # a pristine copy is not a modified one, and marking it modified
        # would prompt to save on close having changed nothing.
        tab._last_text = text
        tab.is_modified = False
        # Replace a lone empty Untitled tab rather than leaving it behind,
        # the same way opening a file does (_create_and_add_tab). Opening
        # an example IS opening a document; only File > New, which is a
        # request for a blank one, adds alongside.
        if self._tabs.count() == 2:
            old = self._tabs.widget(0)
            if (old is not tab and not old.file_path and not old.is_modified
                    and not old.editor.toPlainText()):
                self._tabs.removeTab(0)
        idx = self._tabs.indexOf(tab)
        if idx != -1:
            self._tabs.setCurrentIndex(idx)
            self._sync_tab_label(idx, tab)
        self._render(tab, reframe=True)      # also a new tab from a file

    def _open_use_library(self):
        """Pick a library and the file to pull in from it.

        A window rather than a menu of submenus: a library can offer
        dozens of files -- BOSL2 has 23, dotSCAD 276 -- and a submenu that
        long is awkward to aim at and has nowhere to put the description
        that says what each file is for.
        """
        from belfryscad.window.library_manager import UseLibraryDialog
        dlg = getattr(self, "_use_library_dialog", None)
        if dlg is None:
            dlg = UseLibraryDialog(self._insert_use_statement, self)
            self._use_library_dialog = dlg
        else:
            # Reopened: a library may have been installed or removed since.
            dlg._populate()
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _insert_use_statement(self, statement: str):
        tab = self._current_tab()
        if not tab:
            return
        import re
        editor = tab.editor
        text = editor.toPlainText()
        lines = text.split("\n")
        insert_line = 0
        for i, line in enumerate(lines):
            stripped = line.strip()
            if re.match(r"^(use|include)\s+<", stripped):
                insert_line = i + 1
            elif stripped and not stripped.startswith("//"):
                break
        cursor = editor.textCursor()
        cursor.movePosition(cursor.MoveOperation.Start)
        for _ in range(insert_line):
            cursor.movePosition(cursor.MoveOperation.Down)
        cursor.insertText(statement + "\n")

    def _parse_error_to_editor(self, tab, captured: str):
        """Parse the error text from the parser and mark the editor."""
        import re
        m = re.search(r"at line (\d+), column (\d+)", captured)
        if m:
            line, col = int(m.group(1)), int(m.group(2))
            tab.editor.set_error_location(line, col)

    def log(self, text: str):
        self._console.append_output(text)

    def log_to_tab(self, tab, text: str):
        self._console.append_output(text)

    def log_value_to_tab(self, tab, name: str, value: object):
        self._console.append_value(name, value, _pretty_assignment(name, value))

    # ------------------------------------------------------------------
    # Edit operations
    # ------------------------------------------------------------------

    def _clipboard_target(self, method: str):
        """The widget a clipboard action should act on.

        Whatever currently has focus, when it can do that operation at all
        -- otherwise the code editor.

        These live on menu QActions carrying the standard Cmd+X/C/V/A
        sequences, and a QAction shortcut is WindowShortcut by default: it
        fires for the whole window and so *intercepts* the key before the
        focused widget's own built-in handling ever sees it. Sending it
        unconditionally to the editor is why selecting text in the console
        or the AI pane and pressing Cmd+C appeared to do nothing, while
        Copy from that widget's own context menu -- which never goes
        through here -- worked.

        The fallback still matters: with focus on the viewport, which has
        no copy() at all, Cmd+C should still copy from the editor.
        """
        w = QApplication.focusWidget()
        if w is not None and hasattr(w, method):
            return w
        return self._current_editor()

    def _edit_cut(self):
        if (w := self._clipboard_target("cut")) is not None:
            w.cut()

    def _edit_copy(self):
        if (w := self._clipboard_target("copy")) is not None:
            w.copy()

    def _edit_paste(self):
        if (w := self._clipboard_target("paste")) is not None:
            w.paste()

    def _edit_select_all(self):
        if (w := self._clipboard_target("selectAll")) is not None:
            w.selectAll()

    def _selection_expand(self):
        pass  # TODO: walk selection up AST

    def _selection_contract(self):
        pass  # TODO: walk selection down AST

    def _cycle_tab(self, step: int):
        n = self._tabs.count()
        if n > 1:
            self._tabs.setCurrentIndex((self._tabs.currentIndex() + step) % n)
            self._show_current_model()

    def _convert_tabs_to_spaces(self):
        """Every tab to spaces, out to the next indent stop (OpenSCAD's
        Edit > Convert Tabs to Spaces, at our indent size rather than its
        fixed 4). One undo step; nothing happens if there are no tabs."""
        e = self._current_editor()
        if e is None or e.isReadOnly():
            return
        text = e.toPlainText()
        if "\t" not in text:
            return
        converted = "\n".join(line.expandtabs(e._indent_size) for line in text.split("\n"))
        cursor = e.textCursor()
        pos = cursor.position()
        cursor.beginEditBlock()
        cursor.select(QTextCursor.SelectionType.Document)
        cursor.insertText(converted)
        cursor.endEditBlock()
        cursor.setPosition(min(pos, qt_length(converted)))
        e.setTextCursor(cursor)

    def _copy_viewport_image(self):
        """The 3D view as it is now, to the clipboard (OpenSCAD's Edit >
        Copy viewport image)."""
        from PySide6.QtWidgets import QApplication
        QApplication.clipboard().setImage(self._target_viewport().grabFramebuffer())
        self.statusBar().showMessage("Copied the viewport image to the clipboard.", 3000)

    def _move_lines(self, delta: int):
        if e := self._current_editor():
            e._move_lines(delta)

    def _indent(self):
        if e := self._current_editor():
            e._indent_lines()

    def _undent(self):
        if e := self._current_editor():
            e._unindent_lines()

    def _fold_unfold(self):
        if e := self._current_editor():
            e.toggle_fold_at(e.textCursor().blockNumber())

    def _fold_unfold_all(self):
        if e := self._current_editor():
            e.fold_all()

    def _toggle_comment(self):
        if e := self._current_editor():
            self._toggle_line_comment(e, "toggle")

    def _comment(self):
        if e := self._current_editor():
            self._toggle_line_comment(e, "add")

    def _uncomment(self):
        if e := self._current_editor():
            self._toggle_line_comment(e, "remove")

    def _toggle_line_comment(self, editor, mode):
        """The selected lines, commented by `scad_format.comment_lines`; the
        whole lines stay selected, so it can be pressed again."""
        cursor = editor.textCursor()
        doc = editor.document()
        first = doc.findBlock(cursor.selectionStart())
        last = doc.findBlock(cursor.selectionEnd())
        # A selection ending at the very start of a line does not take that line.
        if cursor.hasSelection() and last != first and cursor.selectionEnd() == last.position():
            last = last.previous()
        cursor.setPosition(first.position())
        cursor.setPosition(last.position() + last.length() - 1, cursor.MoveMode.KeepAnchor)
        # Written as an escape: a literal U+2029 here was once normalised to a
        # space, which split lines at every space instead (#830).
        lines = cursor.selectedText().split("\u2029")  # Qt paragraph separator
        new = "\u2029".join(comment_lines(
            lines, mode,
            insert_space=load_preference("editor/commentInsertSpace", bool),
            ignore_empty=load_preference("editor/commentIgnoreEmptyLines", bool),
            indent_size=load_preference("editor/indentSize", int)))
        if new == cursor.selectedText():
            return
        start = cursor.selectionStart()
        cursor.insertText(new)
        cursor.setPosition(start)
        cursor.setPosition(start + len(new.encode("utf-16-le")) // 2, cursor.MoveMode.KeepAnchor)  # Qt counts UTF-16
        editor.setTextCursor(cursor)

    def _find(self):
        tab = self._current_tab()
        if tab:
            tab.editor.show_find(replace=False)

    def _find_replace(self):
        tab = self._current_tab()
        if tab:
            tab.editor.show_find(replace=True)

    def _definition_miss(self, message: str):
        """Report a Go to Definition miss somewhere the user will actually
        see it. It used to go only to the console, which is closable and
        closed by default for many people -- indistinguishable from a menu
        item that does nothing, which is exactly how issue #525 was
        reported."""
        self.log(message)
        self.statusBar().showMessage(message, 6000)

    def _go_to_definition(self, tab, word: str):
        # A builtin has no .scad definition to jump to, and saying "no
        # definition found" about cube() or is_num() reads as a broken
        # feature rather than as an answer (issue #525). The editor's
        # context menu offers the manual directly for these, but the same
        # name can arrive here from a keyboard shortcut or an older menu,
        # so answer it here too rather than relying on the caller.
        kind = CodeEditor.builtin_kind(word)
        if kind is not None:
            url = CodeEditor.openscad_manual_url(word)
            self.log(f"Go to Definition: '{word}' is an OpenSCAD builtin "
                     f"{kind} -- opening the language reference.")
            QDesktopServices.openUrl(QUrl(url))
            return

        scope = getattr(tab, 'root_scope', None)
        if scope is None:
            self._definition_miss(f"Go to Definition: no AST available for "
                                  f"'{word}' -- render or debug first.")
            return

        node = (scope.lookup_variable(word)
                or scope.lookup_function(word)
                or scope.lookup_module(word))

        if node is None:
            self._definition_miss(
                f"Go to Definition: nothing named '{word}' is defined in this "
                f"script or anything it includes.")
            return

        pos = node.position
        def_line = pos.line
        def_file = getattr(pos, 'origin', None)

        # Determine which tab contains the definition
        target_tab = None
        if not def_file or not tab.file_path:
            target_tab = tab
        else:
            def_resolved = str(Path(def_file).resolve())
            tab_resolved = str(Path(tab.file_path).resolve())
            # _RenderWorker always parses a temp copy of the live buffer
            # (see its own doc comment), so a definition in *this* tab's
            # own top-level code reports origin as tab._last_parse_path,
            # not tab.file_path itself -- accept either as "this tab".
            tab_parse_resolved = (
                str(Path(tab._last_parse_path).resolve())
                if getattr(tab, '_last_parse_path', None) else None
            )
            if def_resolved == tab_resolved or def_resolved == tab_parse_resolved:
                target_tab = tab
            else:
                for i in range(self._tabs.count()):
                    t = self._tabs.widget(i)
                    if t and t.file_path and str(Path(t.file_path).resolve()) == def_resolved:
                        target_tab = t
                        self._tabs.setCurrentIndex(i)
                        break
                if target_tab is None:
                    try:
                        with open(def_file, "r", encoding="utf-8") as f:
                            text = f.read()
                    except OSError as e:
                        self.log(f"Go to Definition: cannot open '{def_file}': {e}")
                        return
                    target_tab = self._create_and_add_tab(def_file, text)

        target_tab.views.active.scroll_to_line(def_line)
        idx = self._tabs.indexOf(target_tab)
        if idx >= 0:
            self._tabs.setCurrentIndex(idx)

    # ------------------------------------------------------------------
    # AI chat pane
    # ------------------------------------------------------------------

    def _on_ai_send(self, text: str):
        """Build the tool context on this (the GUI) thread, then hand it to
        the pane to run the turn in a worker. The snapshot is taken fresh
        per turn precisely so tool handlers never touch a live editor from
        the worker thread -- same reason _RenderWorker gets plain source
        text rather than the widget."""
        self._ai_chat_pane.start_turn(text, self._ai_context())

    def _ai_context(self):
        """A fresh AIToolContext for this window, on the GUI thread: for a
        pane turn, and for each external MCP client call (#1231)."""
        from belfryscad.window.library_manager import _library_dir
        from belfryscad.window.ai_tools import AIToolContext

        tabs = self._tab_snapshots()
        png, note = self._capture_viewport_png()
        return AIToolContext(library_dir=_library_dir(), open_tabs=tabs,
                             viewport_png=png, viewport_note=note,
                             geometry_summary=self._geometry_summary(),
                             console_text=self._console_tail(),
                             capture_view=self._capture_view_threadsafe,
                             ask_user=self._ask_user_threadsafe,
                             live_state=self._live_state_threadsafe,
                             request_render=self._render_threadsafe,
                             check_geometry=self._check_geometry_threadsafe,
                             live_tabs=self._live_tabs_threadsafe,
                             project_dirs=self._project_dirs_threadsafe,
                             profile_report=self._profile_report_threadsafe,
                             debug_control=self._debug_threadsafe,
                             tests_dir=self._testing_pane.directory,
                             gui_coverage=lambda: self._coverage)

    def _external_ai_context(self):
        """GUI thread: the context an external MCP client's call runs in.
        Proposals go to this window's review bar under the pane's mode; the
        tools that only work inside the pane's conversation are left out."""
        pane = self._ai_chat_pane
        ctx = self._ai_context()
        ctx.on_proposal = pane.external_proposal.emit
        ctx.mode = pane.mode()
        ctx.ask_user = None
        ctx.on_followup = None
        return ctx

    _AI_CONSOLE_LINES = 200
    _AI_CONSOLE_CHARS = 20_000

    def _console_tail(self) -> str:
        """The end of the console for the read_console tool. Read here on
        the GUI thread, and capped: a long session's console can run to
        megabytes, and only the last render's output is of any use."""
        try:
            text = self._console.toPlainText()
        except Exception:      # noqa: BLE001 -- the turn proceeds without it
            return ""
        lines = text.splitlines()
        clipped = len(lines) > self._AI_CONSOLE_LINES
        tail = "\n".join(lines[-self._AI_CONSOLE_LINES:])
        if len(tail) > self._AI_CONSOLE_CHARS:
            tail = tail[-self._AI_CONSOLE_CHARS:]
            clipped = True
        return ("(earlier output omitted)\n" + tail) if clipped else tail

    def _geometry_summary(self) -> str:
        """Measurements of the last render, as plain text for the
        describe_geometry tool. Computed here on the GUI thread: Manifold
        objects are never handed to the worker."""
        import numpy as np
        bodies = getattr(self, "_bodies", None)
        if not bodies:
            return ""
        lines, total_v, total_a = [], 0.0, 0.0
        open_count = 0
        lo = [float("inf")] * 3
        hi = [float("-inf")] * 3
        failed = None
        for i, cb in enumerate(bodies):
            try:
                if cb.body.is_empty():
                    continue
                # Rebuilt from the mesh: the body itself is a shim with no
                # measurement API, so reading volume() off it silently threw
                # and left this returning "" -- which the AI's
                # describe_geometry reported as "nothing has been rendered".
                m = exporters.body_to_manifold(cb)
                if m.is_empty():
                    # Manifold rejects anything that isn't a closed solid, so
                    # an open shell converts to nothing. Measured from its
                    # triangles instead -- reporting the empty Manifold gave
                    # "0 triangles, genus 1" and an inverted-infinity box for
                    # a surface plainly visible in the viewport.
                    mv, mt = exporters.body_mesh_arrays(cb)
                    if not len(mt):
                        continue
                    bb = [*mv.min(axis=0), *mv.max(axis=0)]
                    for k in range(3):
                        lo[k] = min(lo[k], bb[k])
                        hi[k] = max(hi[k], bb[k + 3])
                    open_count += 1
                    tri = mv[mt.astype(int)]
                    a = float(np.linalg.norm(
                        np.cross(tri[:, 1] - tri[:, 0], tri[:, 2] - tri[:, 0]),
                        axis=1).sum() / 2)
                    total_a += a
                    lines.append(
                        f"  body {i + 1}: an open surface, NOT a closed solid "
                        f"(so it has no volume and cannot take part in CSG); "
                        f"surface area {a:.3f}, size {bb[3] - bb[0]:.3f} x "
                        f"{bb[4] - bb[1]:.3f} x {bb[5] - bb[2]:.3f}, "
                        f"{len(mt)} triangles")
                    continue
                v, a = m.volume(), m.surface_area()
                bb = m.bounding_box()
                total_v += v
                total_a += a
                for k in range(3):
                    lo[k] = min(lo[k], bb[k])
                    hi[k] = max(hi[k], bb[k + 3])
                lines.append(
                    f"  body {i + 1}: volume {v:.3f}, surface area {a:.3f}, "
                    f"size {bb[3] - bb[0]:.3f} x {bb[4] - bb[1]:.3f} x "
                    f"{bb[5] - bb[2]:.3f}, {m.num_tri()} triangles, "
                    f"genus {m.genus()}")
            except Exception as e:      # noqa: BLE001 -- report what we can
                failed = failed or e
                continue
        if not lines:
            # Distinguishable from "nothing rendered": bodies that all fail to
            # measure used to look identical to no bodies at all.
            return (f"Error: the rendered model could not be measured ({failed})."
                    if failed and bodies else "")
        solids = len(lines) - open_count
        headline = f"Rendered model: {solids} solid part(s)"
        if open_count:
            headline += (f" and {open_count} open surface(s) -- an open "
                         f"surface has no volume and cannot be used in CSG "
                         f"or printed")
        return "\n".join([
            headline + ".",
            f"Total volume {total_v:.3f}, total surface area {total_a:.3f}.",
            f"Overall bounding box: [{lo[0]:.3f}, {lo[1]:.3f}, {lo[2]:.3f}] to "
            f"[{hi[0]:.3f}, {hi[1]:.3f}, {hi[2]:.3f}] "
            f"(size {hi[0] - lo[0]:.3f} x {hi[1] - lo[1]:.3f} x {hi[2] - lo[2]:.3f}).",
            "Genus counts through-holes: 0 means none.",
            "Per part:",
            *lines,
        ])

    # Named camera angles for the AI's view_viewport tool, as
    # (azimuth, elevation). Matches the View menu's own presets.
    _AI_VIEW_ANGLES = {
        "front": (270, 0), "back": (90, 0), "left": (180, 0), "right": (0, 0),
        "top": (270, 89), "bottom": (270, -89), "iso": (315, 35),
    }

    def _ask_user_threadsafe(self, questions: list) -> bool:
        """Called from the AI worker thread. Hands the questions to the GUI
        thread and returns at once.

        Nothing waits. Blocking here would hold a tool call -- and on the CLI
        transports an MCP request -- open for however long the user takes to
        think, which outlasts client read timeouts and pins a worker thread
        on something that is not work. The answer comes back as an ordinary
        user message instead, and dismissing the question cancels the turn
        that asked it.
        """
        from PySide6.QtCore import QMetaObject
        if getattr(self, "_ai_ask_dialog", None) is not None:
            return False
        self._ai_ask_pending = questions
        QMetaObject.invokeMethod(self, "_service_ai_ask_request",
                                 Qt.ConnectionType.QueuedConnection)
        return True

    @Slot()
    def _service_ai_ask_request(self):
        """GUI thread: put the questions on screen, modeless."""
        questions = getattr(self, "_ai_ask_pending", None)
        if not questions:
            return
        self._ai_ask_pending = None
        try:
            from belfryscad.window.ai_question_dialog import AIQuestionDialog
            dlg = AIQuestionDialog(questions, parent=self)
        except Exception as e:      # noqa: BLE001
            self.log(f"AI question dialog failed: {e}")
            return
        self._ai_ask_dialog = dlg
        dlg.finished.connect(lambda code, d=dlg: self._on_ai_ask_finished(code, d))
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _on_ai_ask_finished(self, code, dlg):
        self._ai_ask_dialog = None
        pane = getattr(self, "_ai_chat_pane", None)
        if pane is None:
            return
        if code != QDialog.DialogCode.Accepted:
            # Dismissed. Stop the work that asked -- carrying on would mean
            # proceeding with exactly the guess the question existed to avoid.
            pane.cancel_turn()
            return
        text = self._format_ai_answers(dlg.questions, dlg.answers)
        if text:
            pane.submit_user_text(text)
        else:
            # Accepted with nothing chosen and nothing typed. Treated as a
            # dismissal rather than sent as an empty answer, which would read
            # to the model as "none of the above".
            pane.cancel_turn()

    @staticmethod
    def _format_ai_answers(questions: list, answers: list) -> str:
        """The answers as the user would have typed them."""
        lines = []
        for spec, ans in zip(questions, answers):
            picked = ans.get("selected") or []
            note = (ans.get("note") or "").strip()
            if not picked and not note:
                continue
            body = ", ".join(picked) if picked else ""
            if note:
                body = f"{body} ({note})" if body else note
            lines.append(f"{spec.get('question', '').strip()} {body}".strip())
        return "\n".join(lines)

    def _render_busy(self) -> bool:
        """Whether a render is still running. A render is asynchronous, so
        the AI's tools have to distinguish "nothing rendered" from "not
        rendered yet"."""
        return any(t.isRunning() for _, _, t in self._render_jobs)

    def _tab_snapshots(self) -> list:
        """Every open .scad tab, as plain data. Read on the GUI thread and
        handed over as text so tool handlers never touch a live editor from
        the worker."""
        from belfryscad.window.ai_tools import TabSnapshot
        tabs = []
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab is None:
                continue
            if tab.file_path and not tab.file_path.lower().endswith(".scad"):
                continue
            tabs.append(TabSnapshot(
                id=tab.chat_id,
                name=tab.display_name(),
                path=tab.file_path,
                modified=tab.is_modified,
                text=tab.editor.toPlainText(),
            ))
        return tabs

    def _project_dirs(self) -> list:
        """Directories holding the user's open scripts. These bound what the
        project file tools may read: opening a file is what makes its
        folder legible, so nothing outside one is reachable."""
        from pathlib import Path as _P
        seen, out = set(), []
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            path = getattr(tab, "file_path", None) if tab else None
            if not path:
                continue
            d = _P(path).resolve().parent
            if d not in seen:
                seen.add(d)
                out.append(d)
        return out

    def _live_state_threadsafe(self, want_check: bool = False,
                               want_tabs: bool = False,
                               want_profile: bool = False,
                               timeout: float = 10) -> dict:
        """Called from the AI worker thread: the geometry summary and
        console as they are now, rather than as they were when the turn
        started. Accepting a proposal re-renders, so a model that looks
        after making a change was otherwise shown the state from before
        it."""
        import threading
        from PySide6.QtCore import QMetaObject
        self._ai_state_request = {"done": threading.Event(), "result": None,
                                  "check": want_check, "tabs": want_tabs,
                                  "profile": want_profile}
        QMetaObject.invokeMethod(self, "_service_ai_state_request",
                                 Qt.ConnectionType.QueuedConnection)
        if not self._ai_state_request["done"].wait(timeout):
            return {}
        return self._ai_state_request["result"] or {}

    @Slot()
    def _service_ai_state_request(self):
        req = getattr(self, "_ai_state_request", None)
        if not req:
            return
        try:
            res = {"geometry": self._geometry_summary(),
                   "console": self._console_tail(),
                   "rendering": self._render_busy()}
            if req.get("check"):
                res["check"] = self._geometry_check()
            if req.get("tabs"):
                res["tabs"] = self._tab_snapshots()
                res["project_dirs"] = self._project_dirs()
            if req.get("profile"):
                res["profile"] = self._profile_report()
            req["result"] = res
        finally:
            # Set even if reading threw, or the worker blocks for the full
            # timeout to learn nothing.
            req["done"].set()

    def _live_tabs_threadsafe(self) -> list:
        """The open scripts as they are now. The per-turn snapshot goes
        stale the moment the user types, and a model reasoning about text
        that no longer exists wastes a turn at best."""
        return self._live_state_threadsafe(want_tabs=True).get("tabs") or []

    def _project_dirs_threadsafe(self) -> list:
        return self._live_state_threadsafe(want_tabs=True).get(
            "project_dirs") or []

    _AI_PROFILE_SITES = 25

    def _profile_report(self) -> str:
        """The last profiled render as text, for the AI's read_profile.

        The slowest call sites rather than the whole tree: the tree is what
        the ProfileViewer is for, and a BOSL2 render has thousands of nodes.
        Self time is what ranks them -- cumulative time would put the
        top-level call first every time and say nothing.
        """
        result = getattr(self, "_last_profile_result", None)
        if not result:
            return ""
        try:
            # Percentages are of resolve_time, not of the whole render:
            # self times sum to resolve_time + unattributed_time, so this is
            # the only denominator they honestly add up against.
            resolve = result.resolve_time or 0.0
            generate = getattr(result, "generate_time", 0.0) or 0.0
            total = getattr(result, "total_time", 0.0) or (resolve + generate)
            unattributed = getattr(result, "unattributed_time", 0.0) or 0.0
            sites = sorted(result.call_sites,
                           key=lambda s: s.self_time, reverse=True)
            pct = (lambda t: 100 * t / resolve) if resolve > 0 else (lambda t: 0.0)
            lines = [
                f"Profiled render: {total * 1000:.1f} ms total -- "
                f"{resolve * 1000:.1f} ms running the script, "
                f"{generate * 1000:.1f} ms building geometry.",
            ]
            if total > 0 and generate > resolve:
                # Worth saying plainly: rewriting the script cannot help much
                # when most of the time is Manifold doing boolean work.
                lines.append(
                    f"Most of the time ({100 * generate / total:.0f}%) went on "
                    f"geometry, not on script evaluation -- that is Manifold "
                    f"doing CSG, and is reduced by making the model simpler "
                    f"(fewer/cheaper booleans, lower $fn), not by rewriting "
                    f"the script's logic.")
            lines.append(
                f"{len(result.call_sites)} call site(s). Percentages below are "
                f"of the {resolve * 1000:.1f} ms script time"
                + (f"; {100 * unattributed / resolve:.0f}% of that is "
                   f"top-level code outside any call." if resolve > 0
                      and unattributed else "."))
            lines.append(
                f"The {min(len(sites), self._AI_PROFILE_SITES)} slowest by "
                f"self time (time in the call itself, not its children):")
            for s in sites[:self._AI_PROFILE_SITES]:
                where = self._display_profile_origin(s.call_origin)
                lines.append(
                    f"  {s.name} ({s.kind}) called {s.call_count}x from "
                    f"{s.caller_name} at {where}:{s.call_line}:"
                    f"{s.call_column} -- self {s.self_time * 1000:.1f} ms "
                    f"({pct(s.self_time):.1f}%), total "
                    f"{s.cumulative_time * 1000:.1f} ms "
                    f"({pct(s.cumulative_time):.1f}%)")
            return "\n".join(lines)
        except Exception as e:      # noqa: BLE001
            return f"Error: the profile could not be summarized ({e})."

    def _register_temp_path(self, path: str, tab: "FileTab"):
        """Remember that `path` is really `tab`, for message rewriting.

        Both spellings are stored: macOS resolves /var to /private/var, and
        a message can come back carrying either, so matching only the one we
        handed out would silently miss half of them.
        """
        label = tab.message_label()
        self._path_labels[path] = label
        try:
            self._path_labels[os.path.realpath(path)] = label
        except OSError:
            pass

    def _relabel_paths(self, text: str) -> str:
        """Replace temp-file paths in an evaluator message with tab names.

        The evaluator names what it actually parsed, which is right of it --
        but a `belfryscad-XXXX.scad` in an error message tells the reader
        nothing. Paths of REAL files (an include, a library) are left alone;
        only the temp files we created are in the map.

        Longest path first, so a directory never eats a filename inside it.
        """
        if not text or not self._path_labels:
            return text
        for path in sorted(self._path_labels, key=len, reverse=True):
            text = scad_temp.name_in(text, path, self._path_labels[path])
        return text

    def _display_profile_origin(self, origin) -> str:
        """A profile call site names the temp file the evaluator parsed;
        show the tab it came from, as the ProfileViewer does."""
        if not origin:
            return "?"
        label = self._path_labels.get(origin)
        return label or Path(origin).name

    def _profile_report_threadsafe(self) -> str:
        return self._live_state_threadsafe(want_profile=True).get("profile", "")

    # ------------------------------------------------------------------
    # Debugger, driven by the AI
    #
    # The session is stateful and the tool interface is not, so each tool
    # call issues one command and then blocks until the session next comes
    # to rest -- a pause, an error, or the end of the run. That is what
    # makes "step and tell me where I am" a single tool call.
    # ------------------------------------------------------------------
    _AI_DEBUG_TIMEOUT = 120
    _AI_MAX_LOCALS = 40
    _AI_MAX_VALUE = 200

    def _ai_debug_notify(self, state: dict):
        """Record where the session has come to rest and wake the waiting
        tool. Called from the same handlers that update the pane, so the
        model and the user are told the same thing."""
        self._ai_debug_state = state
        ev = getattr(self, "_ai_debug_event", None)
        if ev is not None:
            ev.set()

    def _ai_debug_label(self, origin: str) -> str:
        """A file name the model can act on.

        The debugged tab's own code is parsed from an ephemeral temp file,
        so its origin is a random tmp name that means nothing to anyone and
        will not exist once the session ends. Same remap the debugger pane
        does for its own File column.
        """
        import os
        tab = getattr(self, "_debug_tab", None)
        parse_path = getattr(tab, "_last_parse_path", None) if tab else None
        if origin and parse_path:
            try:
                if os.path.realpath(origin) == os.path.realpath(parse_path):
                    return (Path(tab.file_path).name if tab.file_path
                            else tab.display_name())
            except OSError:
                pass
        return Path(origin).name if origin else ""

    def _ai_frame_state(self, origin: str, line: int, all_frame_locals: list,
                        call_stack: list, status: str = "paused",
                        message: str = "") -> dict:
        """One pause, as plain data."""
        def clip(v):
            s = str(v)
            return s if len(s) <= self._AI_MAX_VALUE else s[:self._AI_MAX_VALUE] + "..."

        def frame_line(entry):
            # (kind, name, call_pos, decl_pos) -- raw tuples carry
            # _Position objects that str() renders as memory addresses.
            kind = entry[0] if entry else ""
            if kind == "toplevel":
                return "<toplevel>"
            name = entry[1] if len(entry) > 1 else "?"
            call_pos = entry[2] if len(entry) > 2 else None
            where = ""
            if call_pos is not None:
                cl = getattr(call_pos, "line", None)
                co = self._ai_debug_label(getattr(call_pos, "origin", "") or "")
                if cl:
                    where = f", called from {co}:{cl}" if co else f", called from line {cl}"
            return f"{name}() [{kind}]{where}"

        frames = []
        for fr in (all_frame_locals or [])[:12]:
            merged = {**(fr.get("outer_scope") or {}),
                      **(fr.get("local_scope") or {})}
            # The script's own names first: a frame carries nine or so $
            # specials ($fa, $vpt, $parent_modules...) that would otherwise
            # crowd out what was actually asked about, and the list is
            # truncated.
            names = sorted(merged, key=lambda n: (n.startswith("$"), n))
            names = names[:self._AI_MAX_LOCALS]
            frames.append({
                "variables": {n: clip(merged[n]) for n in names},
                "truncated": max(0, len(merged) - len(names)),
            })
        return {
            "status": status,
            "file": self._ai_debug_label(origin),
            "line": line,
            "message": message,
            "stack": [frame_line(e) for e in reversed((call_stack or [])[-20:])],
            "frames": frames,
        }

    def _debug_threadsafe(self, action: str, arg=None) -> dict:
        """Called from the AI worker thread. Issues one debugger command on
        the GUI thread, then waits for the session to come to rest."""
        import threading
        from PySide6.QtCore import QMetaObject
        self._ai_debug_event = threading.Event()
        self._ai_debug_state = None
        self._ai_debug_cmd = (action, arg)
        QMetaObject.invokeMethod(self, "_service_ai_debug_cmd",
                                 Qt.ConnectionType.QueuedConnection)
        if action == "state":
            # Nothing to wait for -- the slot answers immediately.
            if not self._ai_debug_event.wait(10):
                return {"status": "error", "message": "the GUI did not respond."}
            return self._ai_debug_state or {"status": "idle"}
        # A to_child step that matches no target degrades into a continue,
        # running to the end and taking the session with it. The common
        # case -- stepping from a module's own children(), which used to
        # find no target at all -- is fixed in evaluator 0.26.1; this stays
        # as the honest answer for whatever else reaches no child.
        stepping_to_child = (action == "resume" and arg == "to_child")

        if not self._ai_debug_event.wait(self._AI_DEBUG_TIMEOUT):
            return {"status": "running",
                    "message": (f"still running after {self._AI_DEBUG_TIMEOUT}s "
                                f"without reaching a breakpoint.")}
        state = self._ai_debug_state or {"status": "idle"}
        if stepping_to_child and state.get("status") == "finished":
            state = dict(state)
            state["message"] = (
                "to_child did not stop at a child: it found nothing to "
                "match, so it behaved like continue and the script ran to "
                "the end. The session has ended. Use into, which steps into "
                "the call itself, rather than repeating this.")
        return state

    @Slot()
    def _service_ai_debug_cmd(self):
        action, arg = getattr(self, "_ai_debug_cmd", (None, None))
        try:
            if action == "start":
                self._ai_debug_do_start(arg or {})
            elif action == "resume":
                self._ai_debug_do_resume(arg)
            elif action == "stop":
                if self._debug_session and self._debug_session.is_running():
                    self._on_debug_stop()
                self._ai_debug_notify({"status": "stopped"})
            elif action == "state":
                running = bool(self._debug_session
                               and self._debug_session.is_running())
                if not running:
                    self._ai_debug_notify({"status": "idle"})
                else:
                    last = getattr(self, "_ai_debug_last_pause", None)
                    self._ai_debug_notify(last or {"status": "running"})
        except Exception as e:      # noqa: BLE001 -- reported, never raised
            self._ai_debug_notify({"status": "error", "message": str(e)})

    def _ai_debug_do_start(self, spec: dict):
        tab = self._tab_by_chat_id(spec.get("id"))
        if tab is None:
            self._ai_debug_notify({"status": "error",
                                   "message": "that script is not open."})
            return
        if not tab.editor.toPlainText().strip():
            self._ai_debug_notify({"status": "error",
                                   "message": "that script is empty."})
            return
        if self._debug_session and self._debug_session.is_running():
            self._ai_debug_notify({
                "status": "error",
                "message": ("a debug session is already running -- stop it "
                            "before starting another.")})
            return

        # Set as real gutter breakpoints rather than through a private
        # channel, so the user can see where the model chose to stop.
        # Added to theirs, not replacing them: removing a breakpoint someone
        # placed by hand would be a surprising thing for a tool to do.
        added = []
        for ln in spec.get("breakpoints") or []:
            try:
                block = int(ln) - 1
            except (TypeError, ValueError):
                continue
            if block < 0 or block >= tab.editor.document().blockCount():
                continue
            if block not in tab.editor.breakpoint_lines():
                tab.editor.toggle_breakpoint(block)
                added.append(block + 1)

        idx = self._tabs.indexOf(tab)
        if idx >= 0:
            self._tabs.setCurrentIndex(idx)
        self._ai_debug_started_bps = (tab, added)
        self._ai_debug_last_pause = None
        if added:
            self.log(f"AI: set breakpoint(s) at line {', '.join(map(str, added))}.")
        # _start_debug does the rest -- live-buffer temp file, the parse,
        # and duplicating breakpoint keys under the temp path so they still
        # match. None of that is worth a second implementation.
        self._start_debug()
        if not (self._debug_session and self._debug_session.is_running()):
            self._ai_debug_notify({
                "status": "error",
                "message": ("the session did not start -- the script most "
                            "likely failed to parse; read_console has the "
                            "error.")})

    _AI_DEBUG_COMMANDS = {"continue": "_on_debug_continue",
                          "into": "_on_debug_step_into",
                          "over": "_on_debug_step_over",
                          "out": "_on_debug_step_out",
                          "to_child": "_on_debug_step_to_child"}

    def _ai_debug_has_children(self) -> bool:
        """Whether the current pause is at a module call with children.

        Read from the frame's own $children, which the evaluator maintains
        and which the pause already carries -- the session computes its
        step targets on the debug thread, too late to ask before resuming.
        """
        prev = getattr(self, "_ai_debug_last_pause", None)
        frames = (prev or {}).get("frames") or []
        if not frames:
            return True      # unknown: let the session decide
        raw = (frames[0].get("variables") or {}).get("$children")
        if raw is None:
            return True
        try:
            return float(raw) > 0
        except (TypeError, ValueError):
            return True

    def _ai_debug_do_resume(self, command: str):
        if not (self._debug_session and self._debug_session.is_running()):
            self._ai_debug_notify({
                "status": "idle",
                "message": "no debug session is running."})
            return
        if command == "to_child" and not self._ai_debug_has_children():
            # A to_child step with no child to find never matches its
            # target, so it silently behaves like continue -- running to the
            # next breakpoint or off the end of the script. Returning that
            # as though the step had worked is how a model ends up
            # believing it stepped somewhere it did not.
            self._ai_debug_notify({
                **(getattr(self, "_ai_debug_last_pause", None) or
                   {"status": "paused"}),
                "message": (
                    "Not stepped: no children are bound at this point, so "
                    "to_child has nowhere to go and would have run on to "
                    "the next breakpoint instead. Note this describes the "
                    "moment, not the source -- a call whose children are "
                    "written in the script has none attached until the call "
                    "itself is entered, so step into it first, or use over.")})
            return
        handler = self._AI_DEBUG_COMMANDS.get(command)
        if handler is None:
            self._ai_debug_notify({
                "status": "error",
                "message": (f"unknown command {command!r}; expected one of "
                            f"{', '.join(sorted(self._AI_DEBUG_COMMANDS))}.")})
            return
        getattr(self, handler)()

    def _check_geometry_threadsafe(self) -> str:
        """The AI's check_geometry tool. A generous timeout: this is a full
        topology pass plus the export union, and a Menger sponge is 400,000
        triangles -- far longer than an ordinary state read."""
        return self._live_state_threadsafe(want_check=True, timeout=120).get(
            "check", "")

    def _geometry_check(self) -> str:
        """Mesh soundness of the last render, per part and for the merged
        mesh an export would write.

        Both, because they answer different questions and can disagree: a
        Menger sponge is thousands of individually perfect cubes whose
        concatenation is riddled with duplicate faces, and checking only the
        parts passed it.
        """
        bodies = getattr(self, "_bodies", None)
        if not bodies:
            return ""
        # A 2D result is drawn as a thin slab, which is a perfectly sound
        # solid and says nothing about the shape; OpenSCAD refuses too.
        bodies = [b for b in bodies if not getattr(b, "flat_preview", False)]
        if not bodies:
            return "Current top level object is not a 3D object."
        import numpy as np
        try:
            from openscad_cpp_evaluator import check_mesh
        except ImportError:
            return "Error: this evaluator has no mesh check."

        lines, bad = [], 0
        for n, b in enumerate(bodies, start=1):
            body = getattr(b, "body", None)
            if body is None or body.is_empty():
                continue
            try:
                v, t = exporters.body_mesh_arrays(b)
                d = check_mesh(v.ravel().tolist(), t.ravel().tolist())
            except Exception as e:      # noqa: BLE001
                lines.append(f"  part {n}: could not be checked ({e})")
                continue
            if d.get("ok"):
                lines.append(f"  part {n}: closed manifold solid"
                             + (f" -- but {d['summary']}" if d.get("summary") else ""))
            else:
                bad += 1
                lines.append(f"  part {n}: NOT a closed manifold solid -- "
                             f"{d.get('summary', 'no detail')}")
        if not lines:
            return "The render produced no geometry to check."

        out = [f"{len(lines)} part(s) checked, {bad} unsound.", *lines]

        # What a file would contain, which is not the same question: the
        # parts are unioned on the way out.
        try:
            open_parts = []
            mesh = exporters.merge_bodies_to_mesh(bodies, open_parts)
            if mesh is None:
                out.append("\nMerged for export: nothing would be written.")
            else:
                v = np.asarray(mesh.vert_properties, dtype=np.float32)[:, :3]
                t = np.asarray(mesh.tri_verts, dtype=np.uint32)
                d = check_mesh(v.ravel().tolist(), t.ravel().tolist())
                state = ("a closed manifold solid" if d.get("ok")
                         else "NOT a closed manifold solid")
                out.append(f"\nMerged for export: {len(t)} triangles, {state}"
                           + (f" -- {d['summary']}" if d.get("summary") else "."))
                if d.get("degenerate_faces"):
                    out.append("Zero-area faces are stripped automatically on "
                               "export, so they are not a defect in the file.")
                for p in open_parts:
                    out.append(f"Part {p} is not a closed solid; its surface "
                               f"is written as-is and most slicers reject it.")
        except Exception as e:      # noqa: BLE001
            out.append(f"\nMerged for export: could not be checked ({e}).")
        return "\n".join(out)

    def _render_threadsafe(self, chat_id=None, profile: bool = False) -> bool:
        """The AI's render tool. Queues the render on the GUI thread and
        returns whether there was anything to render -- not whether it
        succeeded, which isn't known until it finishes."""
        from PySide6.QtCore import QMetaObject
        tab = self._tab_by_chat_id(chat_id) if chat_id is not None \
            else self._current_tab()
        if tab is None or not tab.editor.toPlainText().strip():
            return False
        self._ai_render_tab = tab
        self._ai_render_profile = bool(profile)
        QMetaObject.invokeMethod(self, "_render_for_ai",
                                 Qt.ConnectionType.QueuedConnection)
        return True

    @Slot()
    def _render_for_ai(self):
        """invokeMethod resolves by name through the meta-object, so the
        target has to be a registered slot; _render is a plain method with
        arguments."""
        tab = getattr(self, "_ai_render_tab", None)
        if tab is not None:
            # Made active first: the geometry, console and viewport the AI
            # reads afterwards all describe the last render, whichever tab
            # it came from, so leaving a different tab selected would show
            # the user one script and the model another.
            idx = self._tabs.indexOf(tab)
            if idx >= 0:
                self._tabs.setCurrentIndex(idx)
        profile = bool(getattr(self, "_ai_render_profile", False))
        # The report window is the user's own way of reading a profile; when
        # the AI asked for one it reads it through read_profile instead, so
        # popping a window at them unbidden mid-conversation would be noise.
        # Menu-driven profiling still opens it.
        self._suppress_profile_report = profile
        self._render(tab, profile=profile)

    def _capture_view_threadsafe(self, view: str, overrides: dict | None = None):
        """Called from the AI worker thread. Hands the request to the GUI
        thread (only it may touch GL) and waits for the image. Safe from
        deadlock because the GUI thread never waits on the worker."""
        import threading
        from PySide6.QtCore import QMetaObject
        self._ai_view_request = {"view": view, "overrides": overrides or {},
                                 "done": threading.Event(), "result": None}
        QMetaObject.invokeMethod(self, "_service_ai_view_request",
                                 Qt.ConnectionType.QueuedConnection)
        if not self._ai_view_request["done"].wait(20):
            return None
        return self._ai_view_request["result"]

    @Slot()
    def _service_ai_view_request(self):
        """GUI thread: point the camera at the requested angle, grab, and put
        it back. grabFramebuffer() renders offscreen and we restore before
        returning to the event loop, so the visible viewport never flickers."""
        req = getattr(self, "_ai_view_request", None)
        if not req:
            return
        renderer = self._viewport._renderer
        cam = renderer.camera
        # Everything touched here is restored in the finally block: these
        # overrides colour one AI-requested image only, never the user's
        # own display settings.
        saved = (cam.azimuth, cam.elevation, cam.roll, cam.orthographic,
                 renderer.show_axes, renderer.show_edges)
        ov = req.get("overrides") or {}
        try:
            az, el = self._AI_VIEW_ANGLES.get(
                req["view"], (cam.azimuth, cam.elevation))
            if ov.get("azimuth") is not None or ov.get("elevation") is not None:
                # An explicit angle wins over the named view.
                az = ov.get("azimuth", cam.azimuth)
                el = ov.get("elevation", cam.elevation)
                if az is None:
                    az = cam.azimuth
                if el is None:
                    el = cam.elevation
            cam.azimuth, cam.elevation, cam.roll = az, el, 0.0
            if ov.get("projection") is not None:
                cam.orthographic = ov["projection"] == "orthographic"
            if ov.get("axes") is not None:
                renderer.show_axes = bool(ov["axes"])
            if ov.get("edges") is not None:
                renderer.show_edges = bool(ov["edges"])

            png, _note = self._capture_viewport_png()
            if png:
                import base64
                req["result"] = (base64.b64encode(png).decode("ascii"),
                                 self._describe_ai_view(req["view"], ov, az, el))
        except Exception as e:      # noqa: BLE001 -- the tool reports failure
            self.log(f"AI: could not render the {req['view']} view: {e}")
        finally:
            (cam.azimuth, cam.elevation, cam.roll, cam.orthographic,
             renderer.show_axes, renderer.show_edges) = saved
            req["done"].set()

    @staticmethod
    def _describe_ai_view(view: str, ov: dict, az: float, el: float) -> str:
        """Caption telling the model exactly what it's looking at -- it
        can't tell an orthographic view from a perspective one by eye."""
        if ov.get("azimuth") is not None or ov.get("elevation") is not None:
            head = f"View at azimuth {az:.0f}°, elevation {el:.0f}°"
        else:
            head = f"{view.capitalize()} view"
        extra = []
        if ov.get("projection"):
            extra.append(ov["projection"])
        if ov.get("axes") is not None:
            extra.append("axes on" if ov["axes"] else "axes off")
        if ov.get("edges") is not None:
            extra.append("edges on" if ov["edges"] else "edges off")
        return f"{head} ({', '.join(extra)})" if extra else head

    _AI_VIEWPORT_MAX_PX = 1024

    def _capture_viewport_png(self) -> tuple[bytes | None, str]:
        """Grab the viewport for the view_viewport tool. Must happen here,
        on the GUI thread -- grabFramebuffer() touches the GL context. Taken
        once per turn alongside the text snapshot, and scaled down: a retina
        viewport is far larger than any model needs and costs prompt tokens
        for nothing."""
        from belfryscad.window.ai_tools import image_to_png
        try:
            png = image_to_png(self._viewport.grabFramebuffer(),
                               self._AI_VIEWPORT_MAX_PX)
            if png is None:
                return None, ""
            cam = self._viewport._renderer.camera
            note = (f"Rendered viewport, azimuth {cam.azimuth:.0f}°, "
                    f"elevation {cam.elevation:.0f}°")
            return png, note
        except Exception as e:      # noqa: BLE001 -- the turn proceeds without it
            self.log(f"AI: could not capture the viewport: {e}")
            return None, ""

    def _tab_by_chat_id(self, chat_id: int):
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab is not None and tab.chat_id == chat_id:
                return tab
        return None

    def _on_ai_proposal_accepted(self, proposal):
        """Apply a change the user accepted in the chat pane's review bar.
        Goes through replace_span + source_edited_externally, the same path
        "Edit as..."/"Reformat Selection" use, so it lands as one clean undo
        step and triggers a re-render."""
        if proposal.kind == "test_edit":
            # A .scadtest on disk rather than an open buffer. Accepting is
            # the prompt, so writing here does not break "never write to
            # disk unprompted".
            if not self._write_test_file(proposal.filename, proposal.new_content):
                return
            self.log(f"AI: updated {os.path.basename(proposal.filename)}")
            if self._testing_pane.directory():
                self._open_testing_pane(directory=self._testing_pane.directory())
            return
        if proposal.kind == "edit":
            tab = self._tab_by_chat_id(proposal.tab_id)
            if tab is None:
                self.log("AI: that script is no longer open; change not applied.")
                return
            if tab.editor.isReadOnly():
                self.log("AI: that script is read-only; change not applied.")
                return
            if proposal.param_changes:
                # Re-applied to the live buffer, not taken as finished text:
                # the Customizer is the pane the user is most likely to be
                # moving while the turn runs, and rewriting the file from
                # the turn-start snapshot would put their values back.
                from belfryscad.window.customizer import (
                    describe_parameters, write_back_value)
                live = tab.editor.toPlainText()
                have = {p["name"] for p in describe_parameters(live)}
                missing = [n for n in proposal.param_changes if n not in have]
                if missing:
                    self.log(f"AI: {', '.join(missing)} no longer "
                             f"{'is' if len(missing) == 1 else 'are'} a "
                             f"parameter of this script; nothing was applied.")
                    return
                new_text = live
                for pname, pvalue in proposal.param_changes.items():
                    new_text = write_back_value(new_text, pname, pvalue)
                if new_text == live:
                    self.log("AI: those parameters already have those "
                             "values; nothing was applied.")
                    return
                tab.editor.replace_text(0, len(live), new_text)
            elif proposal.anchor is not None:
                # Re-found in the live buffer rather than trusting the
                # whole-file content built from the turn-start snapshot: the
                # user may have typed since, and rewriting only this span
                # keeps whatever else they changed. A buffer that moved so
                # far the anchor is gone refuses instead of guessing.
                live = tab.editor.toPlainText()
                found = live.count(proposal.anchor)
                if found != 1:
                    self.log(
                        "AI: the text this change was anchored to "
                        + ("is no longer in the script" if found == 0
                           else f"now appears {found} times")
                        + "; the script changed since it was proposed, so "
                          "nothing was applied. Ask for it again.")
                    return
                start = live.index(proposal.anchor)
                tab.editor.replace_text(start, start + len(proposal.anchor),
                                        proposal.replacement or "")
            else:
                tab.editor.replace_text(0, len(tab.editor.toPlainText()),
                                        proposal.new_content)
            tab.editor.source_edited_externally.emit()
            idx = self._tabs.indexOf(tab)
            if idx >= 0:
                self._tabs.setCurrentIndex(idx)
        else:
            # New script: open it as an unsaved tab and let the user choose
            # where it goes -- never write to disk unprompted.
            self._new_document()
            tab = self._current_tab()
            if tab is not None:
                tab.suggested_name = proposal.filename or None
                tab.editor.setPlainText(proposal.new_content)
                idx = self._tabs.indexOf(tab)
                if idx >= 0:
                    self._sync_tab_label(idx, tab)
                tab.editor.source_edited_externally.emit()

    def _edit_customizer_parameter(self, tab, word: str):
        """CodeEditor's "Edit Parameter '<word>'..." context-menu action --
        the same ParameterEditorDialog CustomizerPane's own right-click menu
        opens, reachable directly from any use of the name in the code
        editor (not just its declaration line, and not just from the
        Customizer dock)."""
        from belfryscad.window.customizer import scan_parameters, replace_parameter
        from belfryscad.window.customizer_param_dialog import ParameterEditorDialog

        source = tab.editor.toPlainText()
        params = scan_parameters(source)
        param = next((p for p in params if p.name == word), None)
        if param is None:
            return
        tabs = list(dict.fromkeys(p.tab for p in params))
        dlg = ParameterEditorDialog(
            existing_tabs=tabs, existing_names=[p.name for p in params],
            editing=param, parent=self,
        )
        if dlg.exec() != dlg.DialogCode.Accepted:
            return
        result = dlg.result_values()
        if result is None:
            return
        _name, default, description, _tab, constraint = result
        new_source = replace_parameter(source, word, default, description, constraint)
        if tab is self._current_tab():
            self._on_customizer_source_changed(new_source)
        else:
            # _on_customizer_source_changed always targets _current_tab();
            # editing a parameter from a background tab's editor (e.g. one
            # opened via Go to Definition into a use<>d library file) needs
            # its own direct write, with no Customizer-pane/render-timer
            # side effects on a tab that isn't even visible.
            cursor_pos = tab.editor.textCursor().position()
            tab.editor.setPlainText(new_source)
            cursor = tab.editor.textCursor()
            cursor.setPosition(min(cursor_pos, qt_length(new_source)))
            tab.editor.setTextCursor(cursor)

    def _insert_template(self):
        if e := self._current_editor():
            e.show_template_menu()

    def _manage_templates(self):
        from belfryscad.window.template_manager import TemplateManager
        dlg = getattr(self, "_template_manager", None)
        if dlg is None:
            dlg = self._template_manager = TemplateManager(self)
        elif not dlg.isVisible():
            dlg._reload()     # the folder may have changed since it was last open
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        return dlg

    def _current_editor(self):
        """The view of the current tab last worked in (View > Split)."""
        tab = self._current_tab()
        return tab.views.active if tab else None

    # ------------------------------------------------------------------
    # View operations
    # ------------------------------------------------------------------

    # ------------------------------------------------------------------
    # Debug session
    # ------------------------------------------------------------------

    def _show_animate(self):
        self._animate_dock.show()
        self._animate_dock.raise_()
        self._animate_pane._fps_edit.setFocus()
        self._animate_pane._fps_edit.selectAll()

    def _collect_breakpoints(self) -> dict[str, set[int]]:
        """Breakpoints from all open tabs (per-file, 1-indexed)."""
        breakpoints: dict[str, set[int]] = {}
        for i in range(self._tabs.count()):
            t = self._tabs.widget(i)
            if t and t.file_path and t.editor.breakpoint_lines():
                bp_set = {bn + 1 for bn in t.editor.breakpoint_lines()}
                breakpoints[str(Path(t.file_path).resolve())] = bp_set
        return breakpoints

    def _on_breakpoints_changed(self):
        """A breakpoint was toggled in some tab's editor gutter. If a debug
        session is currently running/paused, push the updated breakpoint
        set to it immediately — otherwise a newly-added breakpoint would
        silently have no effect until the session is restarted."""
        if self._debug_session is not None and self._debug_session.is_running():
            self._debug_session.set_breakpoints(self._collect_breakpoints())

    def _start_debug(self):
        tab = self._current_tab()
        if not tab:
            return
        # While paused, Shift+F6 acts as Continue
        if self._debug_session and self._debug_session.is_running():
            self._on_debug_continue()
            return
        # Stop any existing session before starting a new one
        if self._debug_session:
            self._set_debug_busy(False)
            self._debug_session.paused.disconnect()
            self._debug_session.error_break.disconnect()
            self._debug_session.finished.disconnect()
            self._debug_session.errored.disconnect()
            self._debug_session.logged.disconnect()
            self._debug_session.logged_value.disconnect()
            self._debug_session.stop()
            self._debug_session = None

        source = tab.editor.toPlainText()
        if not source.strip():
            return

        self._console.clear()

        from openscad_cpp_evaluator import parse as _oce_parse, ParseError

        # Always parse the live buffer, same as _do_render (see its own
        # doc comment) -- the debug session had the identical
        # stale-on-disk-content bug: "if tab.file_path: parse_path =
        # tab.file_path" ignored *source* entirely for any saved tab.
        # Written into file_path's own directory (when set) so relative
        # use/include still resolve. The debug session owns the temp's
        # lifetime -- it unlinks cleanup_path when it ends.
        parse_path = cleanup_path = overrides.write_temp(
            source, overrides.assignments(tab.customizer_overrides),
            near=tab.file_path or tab.resolve_near)
        tab._last_parse_path = parse_path

        # checkDebug()/AST positions now always report *parse_path* as
        # their origin for this tab's own top-level code (verified
        # directly against the real debug hook -- see
        # project_render_stale_buffer_bug memory), never file_path, so
        # that's the identity the C++ hook layer's own fallback
        # (_make_hook's _resolve) needs too.
        current_file = parse_path
        try:
            root_scope = _oce_parse(parse_path)  # for go-to-definition during debug
        except ParseError as e:
            self._parse_error_to_editor(tab, str(e))
            scad_temp.remove(cleanup_path)
            return
        except Exception as e:
            self.log(f"Parse error: {e}")
            scad_temp.remove(cleanup_path)
            return

        tab.editor.clear_errors()
        tab.root_scope = root_scope

        breakpoints = self._collect_breakpoints()
        # _collect_breakpoints keys everything by real file_path, but the
        # C++ hook now reports this tab's own checkpoints under parse_path
        # (the temp file) -- duplicate this tab's own breakpoint set under
        # that key too, or they'd silently never match and stop firing.
        if tab.file_path:
            tab_key = str(Path(tab.file_path).resolve())
            if tab_key in breakpoints:
                breakpoints[str(Path(parse_path).resolve())] = breakpoints[tab_key]

        # Show the debugger dock and bring it to the front
        self._debugger_dock.show()
        self._debugger_dock.raise_()

        self._debug_tab = tab
        self._debug_session = DebugSession(self, manifold_cache=self._csg_cache)
        self._debug_session.paused.connect(
            lambda origin, line, frames, stk, pbodies, perr: self._on_debug_paused(
                origin, line, frames, stk, pbodies, perr)
        )
        self._debug_session.error_break.connect(
            lambda origin, line, msg, frames, stk, pbodies, perr: self._on_debug_error_break(
                origin, line, msg, frames, stk, pbodies, perr)
        )
        self._debug_session.finished.connect(
            lambda bodies, id2node: self._on_debug_finished(bodies, id2node)
        )
        self._debug_session.errored.connect(self._on_debug_error)
        self._debug_session.logged.connect(self._on_debug_print)
        self._debug_session.logged_value.connect(self._on_debug_print_value)

        self._debugger_pane.set_running()
        self._viewport.load_geometry([])
        self._set_debug_busy(True)
        self._debug_session.start(parse_path, breakpoints,
                                self._viewport_params(),
                                current_file=current_file,
                                cleanup_path=cleanup_path)

    def _open_include(self, tab, target: str):
        """Open the file an include/use statement names, found the way the
        renderer finds it: beside the file first, then the libraries (#809)."""
        from belfryscad.scad_deps import _resolve
        base = Path(tab.file_path).parent if tab.file_path else Path.cwd()
        found = _resolve(target, base)
        if found is None:
            self.statusBar().showMessage(f"Can't find \u201c{target}\u201d beside this file or in the libraries.", 5000)
            return
        t, idx = self._find_or_open_tab(str(found))
        if t is not None:
            self._tabs.setCurrentIndex(idx)

    def _find_or_open_tab(self, file_path: str):
        """Return the tab for *file_path*, opening it in a new tab if needed."""
        resolved = str(Path(file_path).resolve())
        for i in range(self._tabs.count()):
            t = self._tabs.widget(i)
            if not t:
                continue
            # _last_parse_path as well as file_path: a modified tab renders
            # from a temp copy of its live buffer, so anything reporting a
            # source location -- a profile call site, an error -- names that
            # temp path, not the tab's own. Matching only file_path missed
            # every such row, and the fallback open below cannot rescue it
            # either: the temp file is unlinked once the render ends, so the
            # read fails and the caller silently does nothing.
            for p in (t.file_path, getattr(t, '_last_parse_path', None)):
                if p and str(Path(p).resolve()) == resolved:
                    return t, i
        try:
            with open(file_path, "r", encoding="utf-8") as f:
                text = f.read()
        except OSError:
            return None, -1
        new_tab = self._create_and_add_tab(file_path, text)
        idx = self._tabs.indexOf(new_tab)
        return new_tab, idx

    def _clear_all_execution_lines(self):
        for i in range(self._tabs.count()):
            t = self._tabs.widget(i)
            if t:
                t.editor.clear_execution_line()

    def _show_debug_line(self, origin: str, line: int):
        """Switch to the correct editor tab for *origin* and highlight *line*."""
        self._clear_all_execution_lines()
        tab = self._debug_tab
        if tab is None:
            return
        # _start_debug always parses this tab's own live buffer from a temp
        # file (tab._last_parse_path), so checkpoints in its own top-level
        # code report *that* as origin, not tab.file_path -- accept either
        # as "this tab" (same identity mismatch _go_to_definition has).
        identities = [p for p in (tab.file_path, getattr(tab, '_last_parse_path', None)) if p]
        is_current_tab = not origin or not identities or any(
            str(Path(origin).resolve()) == str(Path(p).resolve()) for p in identities
        )
        if is_current_tab:
            tab.editor.set_execution_line(line)
            self._tabs.setCurrentWidget(tab)
        else:
            target_tab, idx = self._find_or_open_tab(origin)
            if target_tab is not None:
                target_tab.editor.set_execution_line(line)
                self._tabs.setCurrentIndex(idx)

    def _on_debug_paused(self, origin: str, line: int, all_frame_locals: list, call_stack: list,
                        partial_bodies=None, partial_error: str | None = None):
        if not self._debug_tab:
            return
        self._set_debug_busy(False)
        if partial_bodies is not None:
            try:
                self._viewport.load_geometry(partial_bodies)
            except Exception as e:
                # Never let a live partial-render display failure abort the
                # rest of the pause UI update (pane state, execution-line
                # highlight, locals) — it's a best-effort preview.
                self.log(f"WARNING: live partial render failed to display: {e}")
        self._debugger_pane.set_paused(line, all_frame_locals, call_stack, origin=origin,
                                       partial_error=partial_error, main_file=self._debug_tab.file_path or "",
                                       parse_path=getattr(self._debug_tab, '_last_parse_path', None) or "")
        innermost = all_frame_locals[0] if all_frame_locals else {}
        locals_dict = {**innermost.get("outer_scope", {}), **innermost.get("local_scope", {})}
        # Only apply $vp* values the script itself assigned (dyn_explicit) --
        # local_scope also carries $vp* pre-seeded from the camera position
        # at render start (see _viewport_params), which would otherwise
        # "snap back" the camera to that stale position on every single
        # pause, undoing anything the user manually orbited/panned/zoomed
        # to while paused between steps.
        explicit = innermost.get("dyn_explicit", set())
        self._apply_vp_params({k: locals_dict[k] for k in ("$vpt", "$vpr", "$vpd", "$vpf")
                                if k in explicit and k in locals_dict})
        self._show_debug_line(origin, line)
        self._set_debug_locals_on_visible(locals_dict)
        self._ai_debug_last_pause = self._ai_frame_state(
            origin, line, all_frame_locals, call_stack)
        self._ai_debug_notify(self._ai_debug_last_pause)

    def _on_debug_error_break(self, origin: str, line: int, msg: str, all_frame_locals: list, call_stack: list,
                              partial_bodies=None, partial_error: str | None = None):
        if not self._debug_tab:
            return
        self._set_debug_busy(False)
        if partial_bodies is not None:
            try:
                self._viewport.load_geometry(partial_bodies)
            except Exception as e:
                self.log(f"WARNING: live partial render failed to display: {e}")
        self._debugger_pane.set_error_break(line, msg, all_frame_locals, call_stack, origin=origin,
                                            partial_error=partial_error, main_file=self._debug_tab.file_path or "",
                                            parse_path=getattr(self._debug_tab, '_last_parse_path', None) or "")
        innermost = all_frame_locals[0] if all_frame_locals else {}
        locals_dict = {**innermost.get("outer_scope", {}), **innermost.get("local_scope", {})}
        self._show_debug_line(origin, line)
        self._set_debug_locals_on_visible(locals_dict)

    def _clear_all_debug_locals(self):
        for i in range(self._tabs.count()):
            t = self._tabs.widget(i)
            if t:
                t.editor.set_debug_locals(None)

    def _set_debug_locals_on_visible(self, locals_dict: dict):
        """Clear debug locals from all editors, set them on the currently visible tab."""
        self._clear_all_debug_locals()
        visible = self._current_tab()
        if visible:
            visible.editor.set_debug_locals(locals_dict)
        self._viewport.set_debug_paused(True)

    def _on_debug_finished(self, bodies, id_to_node):
        from openscad_cpp_evaluator import to_renderable_bodies

        tab = self._debug_tab
        if not tab:
            return
        self._set_debug_busy(False)
        self._ai_debug_last_pause = None
        self._ai_debug_notify({"status": "finished",
                               "message": "the script ran to completion."})
        self.id_to_node = id_to_node
        self._rendered_tab = tab
        self._clear_all_debug_locals()
        self._clear_all_execution_lines()
        self._debugger_pane.set_idle()
        self._debug_session = None
        self._debug_tab = None
        self._tabs.setCurrentWidget(tab)
        if not bodies:
            self.log("Debug: no geometry produced.")
            return

        bodies = to_renderable_bodies(bodies)
        try:
            self._viewport.load_geometry(bodies)
        except Exception as e:
            import traceback
            self.log(f"GPU upload error: {e}\n{traceback.format_exc()}")
            return
        self._bodies = bodies
        self._update_measure_actions_enabled()
        try:
            import numpy as np
            mins, maxs = [], []
            for b in bodies:
                if b.body.is_empty():
                    continue
                v = np.asarray(b.body.to_mesh().vert_properties[:, :3])
                mins.append(v.min(axis=0))
                maxs.append(v.max(axis=0))
            if mins:
                bb_min = np.min(mins, axis=0).astype(np.float32)
                bb_max = np.max(maxs, axis=0).astype(np.float32)
                self._viewport.frame_scene(bb_min, bb_max)
                self.log("Debug: completed.")
        except Exception:
            pass

    def _on_debug_error(self, msg: str):
        error_tab = self._debug_tab
        self._set_debug_busy(False)
        self._ai_debug_last_pause = None
        self._ai_debug_notify({"status": "error", "message": msg})
        self._clear_all_debug_locals()
        self._clear_all_execution_lines()
        self._debugger_pane.set_idle()
        self._debug_session = None
        self._debug_tab = None
        if error_tab is not None:
            self._tabs.setCurrentWidget(error_tab)
        self.log(f"Debug error:\n{msg}")

    def _set_debug_busy(self, busy: bool):
        self._viewport.set_debug_busy(busy)

    def _on_debug_continue(self):
        if not self._debug_session:
            return
        mods = self._debugger_pane.get_modifications()
        self._clear_all_debug_locals()
        self._clear_all_execution_lines()
        self._debugger_pane.set_running()
        self._set_debug_busy(True)
        self._debug_session.resume("continue", mods)

    def _on_debug_pause(self):
        if not self._debug_session:
            return
        self._debug_session.pause()

    def _on_debug_step_into(self):
        if not self._debug_session:
            return
        mods = self._debugger_pane.get_modifications()
        self._clear_all_debug_locals()
        self._clear_all_execution_lines()
        self._debugger_pane.set_running()
        self._set_debug_busy(True)
        self._debug_session.resume("step_into", mods)

    def _on_debug_step_over(self):
        if not self._debug_session:
            return
        mods = self._debugger_pane.get_modifications()
        self._clear_all_debug_locals()
        self._clear_all_execution_lines()
        self._debugger_pane.set_running()
        self._set_debug_busy(True)
        self._debug_session.resume("step_over", mods)

    def _on_debug_step_out(self):
        if not self._debug_session:
            return
        mods = self._debugger_pane.get_modifications()
        self._clear_all_debug_locals()
        self._clear_all_execution_lines()
        self._debugger_pane.set_running()
        self._set_debug_busy(True)
        self._debug_session.resume("step_out", mods)

    def _on_debug_step_to_child(self):
        if not self._debug_session:
            return
        mods = self._debugger_pane.get_modifications()
        self._clear_all_debug_locals()
        self._clear_all_execution_lines()
        self._debugger_pane.set_running()
        self._set_debug_busy(True)
        self._debug_session.resume("step_to_child", mods)

    def _on_debug_restart(self):
        restart_tab = self._debug_tab
        self._set_debug_busy(False)
        self._clear_all_debug_locals()
        if self._debug_session:
            self._debug_session.paused.disconnect()
            self._debug_session.error_break.disconnect()
            self._debug_session.finished.disconnect()
            self._debug_session.errored.disconnect()
            self._debug_session.logged.disconnect()
            self._debug_session.logged_value.disconnect()
            self._debug_session.stop()
            self._debug_session = None
        self._clear_all_execution_lines()
        self._debug_tab = None
        if restart_tab is not None:
            self._tabs.setCurrentWidget(restart_tab)
        self._start_debug()

    def _on_debug_stop(self):
        if not self._debug_session:
            return
        stop_tab = self._debug_tab
        self._set_debug_busy(False)
        self._clear_all_debug_locals()
        self._clear_all_execution_lines()
        self._debug_session.paused.disconnect()
        self._debug_session.error_break.disconnect()
        self._debug_session.finished.disconnect()
        self._debug_session.errored.disconnect()
        self._debug_session.logged.disconnect()
        self._debug_session.logged_value.disconnect()
        self._debug_session.stop()
        self._debug_session = None
        self._debug_tab = None
        self._debugger_pane.set_idle()
        if stop_tab is not None:
            self._tabs.setCurrentWidget(stop_tab)

    def _on_debug_print(self, text: str):
        if overrides.is_override_warning(text):
            return
        self._console.append_output(text)

    def _on_debug_print_value(self, name: str, value: object):
        self._console.append_value(name, value, _pretty_assignment(name, value))

    def _on_debug_frame_selected(self, file_path: str, line: int):
        if not file_path or not line:
            return
        self._clear_all_execution_lines()
        target_tab, idx = self._find_or_open_tab(file_path)
        if target_tab is not None:
            target_tab.editor.set_execution_line(line)
            self._tabs.setCurrentIndex(idx)

    def _open_preferences(self):
        # Non-modal singleton window, same convention as
        # _open_library_manager -- PreferencesDialog used to be opened via
        # dialog.exec(), which (see PreferencesDialog's own docstring)
        # suppressed View-menu shortcuts for any Viewport nested inside it
        # (namely the Color Theme Manager's live preview) and, separately,
        # left the main viewport visibly black after the modal chain
        # closed on macOS -- both symptoms of the same underlying Qt
        # modal-shortcut/repaint suppression, fixed by dropping modality
        # entirely rather than working around either symptom individually.
        if not hasattr(self, '_preferences_dialog') or self._preferences_dialog is None:
            self._preferences_dialog = PreferencesDialog(parent=self, on_change=self._apply_preferences)
            self._preferences_dialog.destroyed.connect(
                lambda: setattr(self, '_preferences_dialog', None)
            )
        self._preferences_dialog.show()
        self._preferences_dialog.raise_()
        self._preferences_dialog.activateWindow()

    def _apply_preferences(self):
        from belfryscad.window import shortcuts
        if hasattr(self, "_shortcut_bindings"):
            shortcuts.apply(self._shortcut_bindings, shortcuts.load_overrides(app_settings()))
        # The cut-face rule is baked into the geometry at render time, so a
        # change re-renders the current design; the first call (startup)
        # only records it.
        keep = load_preference("viewport/keepMinuendColor", bool)
        rerender = getattr(self, "_keep_minuend_color", None) is not None and keep != self._keep_minuend_color
        self._keep_minuend_color = keep
        if rerender and self._current_tab() is not None:
            self._render()
        family = load_preference("editor/fontFamily")
        size = load_preference("editor/fontSize", int)
        indent = load_preference("editor/indentSize", int)
        show_guide = load_preference("editor/showColumnGuide", bool)
        guide_cols = parse_guide_columns(load_preference("editor/columnGuide"))
        viewer_ipd = load_preference("viewport/viewerIPD", float)
        viewer_screen_dist = load_preference("viewport/viewerScreenDist", float)
        stereo_depth_scale = load_preference("viewport/stereoDepthScale", float)
        anaglyph_rgb = [QColor(load_preference(k)).getRgbF()[:3]
                        for k in ("viewport/anaglyphLeftColor", "viewport/anaglyphRightColor")]
        theme = all_themes().get(load_preference("viewport/colorTheme"), COLOR_THEMES[DEFAULT_COLOR_THEME])
        font = QFont(family, size)
        font.setStyleHint(QFont.StyleHint.Monospace)
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab:
                self._apply_preferences_to_tab(tab, font, indent, show_guide, guide_cols)
                self._sync_tab_label(i, tab)
        # Data-viewer dialogs (VNF/Path/Grid) each own a real Viewport/camera
        # too, so their stereo settings should track preference changes the
        # same way the main window's does, not just at dialog-open time.
        from PySide6.QtWidgets import QApplication
        viewports = [self._viewport] + [
            w._vp for w in QApplication.topLevelWidgets() if hasattr(w, '_vp')
        ]
        for vp in viewports:
            cam = vp._renderer.camera
            cam.viewer_ipd = viewer_ipd
            cam.viewer_screen_dist = viewer_screen_dist
            cam.stereo_depth_scale = stereo_depth_scale
            cam.anaglyph_left_rgb, cam.anaglyph_right_rgb = anaglyph_rgb
            cam.screen_dpi = vp.screen().physicalDotsPerInch()
            vp._renderer.bg_color = theme["background"]
            vp._renderer._default_color = theme["object"]
            vp._renderer.axes_color = theme["axes"]
            vp._renderer.unselected_vertex_color = theme["unselected_vertex"]
            vp.set_orientation_indicator(load_preference("viewport/orientationIndicator"))
            vp.update()
        if hasattr(self, "_act_stereo"):
            self._apply_stereo()
        from belfryscad.window import ai_external
        err = ai_external.sync(_external_ai_context)
        if err:
            self.log(err)

    @staticmethod
    def _apply_preferences_to_tab(tab, font: QFont, indent: int, show_guide: bool,
                                  guide_cols: list[int], views=None):
        for editor in views or tab.views:
            editor.setFont(font)
            editor.set_indent_size(indent)
            editor._column_guide.set_columns(guide_cols)
            editor._column_guide.setVisible(show_guide)
            editor.set_append_line_on_down(
                load_preference("editor/appendLineOnDownArrow", type_=bool))
            editor.set_highlight_current_line(
                load_preference("editor/highlightCurrentLine", type_=bool))
            editor.set_auto_close(load_preference("editor/autoCloseBrackets", type_=bool))
            editor.set_indent_with_tabs(load_preference("editor/indentWithTabs", type_=bool))

    def _park_idle_dock_tabbars(self):
        """Move dock tab bars that have nothing to show out of the way.

        After restoreState(), a tab group whose docks are all hidden keeps
        its QTabBar at the widget default (0, 0) -- which is on top of the
        toolbar, where it shows as a stray one-tab "AI Chat" tab in the
        top-left corner. Qt parks the tab bars it considers idle off-screen
        at negative coordinates; this one is simply never positioned at all,
        because the layout only places a group's bar once that group has
        something to display.

        So park it the same way Qt does, by moving rather than hiding it.
        Hiding was tried first and is wrong: Qt positions the bar when a
        second dock joins the group but does not call setVisible on it, so a
        hidden bar stays hidden and the Customizer/AI Chat tabs never appear.
        Moving leaves visibility alone, and the layout moves it back the
        moment it has real tabs to draw.
        """
        for bar in self.findChildren(QTabBar):
            if bar.parent() is not self:
                continue                      # the document tab bar, etc.
            if bar.count() < 2 and bar.x() >= 0 and bar.y() >= 0:
                bar.move(-600, -530)          # Qt's own parking spot

    def _restore_settings(self):
        s = app_settings()
        # The as-built arrangement, captured before any saved layout is
        # applied over it. This is the only moment it exists, and it is what
        # Reset Panel Layout puts back.
        self._default_window_state = self.saveState()
        geometry = s.value("windowGeometry")
        if geometry is not None:
            self.restoreGeometry(geometry)
        state = s.value("windowState")
        layout_version = s.value("layoutVersion", 0, type=int)
        if state is not None and layout_version == self._LAYOUT_VERSION:
            self._first_show = False
            self.restoreState(state)
            self._park_idle_dock_tabbars()
        perspective = s.value("perspective", True, type=bool)
        self._act_perspective.blockSignals(True)
        self._act_perspective.setChecked(perspective)
        self._act_perspective.blockSignals(False)
        self._toggle_perspective(perspective)
        # "stereo" is on/off; the mode is a preference. Before that, one
        # "stereoMode" setting held both (off/cross/anaglyph), and before
        # THAT "stereo" alone meant cross-eye -- which still reads right.
        old_mode = s.value("stereoMode", None)
        if old_mode is not None:
            s.remove("stereoMode")
            old_mode = str(old_mode)
            s.setValue("stereo", old_mode != "off")
            if old_mode in self._OLD_STEREO_MODES:
                save_preferences({"viewport/stereoMode": self._OLD_STEREO_MODES[old_mode]})
        self._set_stereo(s.value("stereo", False, type=bool))
        word_wrap = s.value("wordWrap", False, type=bool)
        self._act_word_wrap.blockSignals(True)
        self._act_word_wrap.setChecked(word_wrap)
        self._act_word_wrap.blockSignals(False)
        self._toggle_word_wrap(word_wrap)
        self._apply_preferences()

    def showEvent(self, event):
        super().showEvent(event)
        if self._first_show:
            self._first_show = False
            QTimer.singleShot(0, self._set_default_layout)

    def _set_default_layout(self):
        w = self.width()
        h = self.height()
        bottom_h = max(140, h // 6)
        right_w = max(250, w // 4)
        # editor dock: left ~30% of window width
        self.resizeDocks([self._editor_dock], [max(300, w * 3 // 10)], Qt.Orientation.Horizontal)
        # right dock: ~25% of window width
        self.resizeDocks([self._debugger_dock], [right_w], Qt.Orientation.Horizontal)
        # bottom dock area: ~17% of window height
        self.resizeDocks([self._console_dock], [bottom_h], Qt.Orientation.Vertical)
        # right dock: debugger top ~60%, customizer/animate bottom ~40%
        self.resizeDocks([self._debugger_dock, self._customizer_dock],
                         [max(200, (h - bottom_h) * 3 // 5),
                          max(150, (h - bottom_h) * 2 // 5)],
                         Qt.Orientation.Vertical)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape and (
                self._viewport.measure_mode() is not None or self._measurements):
            # Escape peels one layer at a time, cheapest to lose first: a
            # half-taken measurement, then the finished ones on screen,
            # then the tool itself. Measurements clear even when the tool
            # is off, since that is when they are most likely just clutter.
            if self._viewport.cancel_measurement():
                return
            if self._measurements:
                self._clear_measurements()
                return
            self._act_measure_distance.setChecked(False)
            self._act_measure_angle.setChecked(False)
            self._act_measure_features.setChecked(False)
            self._set_measure_mode(None)
            return
        if event.key() == Qt.Key.Key_Escape and self._cancel_busy():
            return
        super().keyPressEvent(event)

    def _cancel_busy(self) -> bool:
        """Stop whatever the busy overlay is counting, if anything.

        Escape and the overlay's close box (#530) are the same action, so
        they share one implementation -- they were separate for about ten
        minutes and immediately disagreed about whether a debug session
        counts.

        A render first: it is the one that is merely slow, where a debug
        session is a deliberate state the user is sitting in.
        """
        # _render_cancel outlives the render it belongs to -- it is only
        # replaced when the next one starts -- so it says "a render has run
        # at some point", not "one is running now". _render_busy() is the
        # question actually being asked; without it every Escape after the
        # first render claimed to cancel one.
        if self._render_cancel is not None and self._render_busy():
            self._render_cancel.set()
            self._set_render_busy(False)
            self.log("Render canceled.")
            return True
        if self._debug_session is not None and self._debug_session.is_running():
            # Through the same handler the Stop button uses, so the panes,
            # execution-line highlights and signal disconnections are all
            # torn down exactly as they are for a deliberate stop.
            self._on_debug_stop()
            self.log("Debug session stopped.")
            return True
        return False

    def closeEvent(self, event):
        # Prompt to save any modified tabs before quitting
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab and not self._confirm_unsaved(tab):
                event.ignore()
                return
        for i in range(self._tabs.count()):
            self._drop_backup(self._tabs.widget(i))
        # Stop animation playback and any pending debounced Customizer
        # render (no more renders get queued) and let any in-flight render
        # thread finish — Qt aborts if a QThread is destroyed while still
        # running.
        self._animate_pane.pause()
        self._customizer_render_timer.stop()
        # Stop any AI turn still streaming. Its worker is a QThread, and
        # destroying a running one is fatal in Qt -- normally masked here
        # because main.py exits via os._exit() and so never runs PySide's
        # shutdown, but anything that exits normally (a test harness, an
        # embedded run) aborts instead of quitting.
        try:
            self._ai_chat_pane.cancel_turn()
        except Exception:      # noqa: BLE001 -- never block a quit
            pass
        self._docs_pane.shutdown()
        if self._render_cancel is not None:
            self._render_cancel.set()
        deadline = time.monotonic() + 5.0
        while any(t.isRunning() for _, _, t in self._render_jobs) and time.monotonic() < deadline:
            QApplication.processEvents()
            time.sleep(0.005)

        if self.persist_settings:
            s = app_settings()
            s.setValue("windowGeometry", self.saveGeometry())
            s.setValue("windowState", self.saveState())
            s.setValue("layoutVersion", self._LAYOUT_VERSION)
            s.setValue("perspective", self._act_perspective.isChecked() if self._perspective_pref is None
                       else self._perspective_pref)
            s.setValue("stereo", self._stereo_on)
            s.setValue("wordWrap", self._act_word_wrap.isChecked())
            # For Reopen the files... (#880), recorded whether or not it is
            # on, so turning it on picks up the session just ended.
            # ponytail: one list for the app, so with several windows the
            # last one closed wins; per-window sessions if anyone needs them.
            tabs = [self._tabs.widget(i) for i in range(self._tabs.count())]
            s.setValue("session/openFiles", [str(t.file_path) for t in tabs if t and t.file_path])
            current = self._current_tab()
            s.setValue("session/currentFile", str(current.file_path) if current and current.file_path else "")
            # Flush settings to disk now: the app exits via os._exit() (see
            # main.py), which skips QSettings' normal sync-on-destruction.
            s.sync()
        # Release all Manifold geometry before shutdown so nanobind sees clean
        # refcounts. Do NOT call gc.collect() here: forcing a GC pass that
        # collects nanobind-wrapped Manifold/CrossSection objects shortly
        # after a background render thread has been active can SIGSEGV
        # (nanobind's object collection isn't safe across threads). Plain
        # refcounting from clearing these references is sufficient for
        # nanobind to free the objects during interpreter shutdown.
        self._bodies = []
        self._geometry = None   # C++-side handle for Export; see _on_render_done
        for tab in self._model_tabs:
            tab.model = None
        self._viewport.load_geometry([])
        super().closeEvent(event)

    def _reset_panel_layout(self):
        """Put the docks back where they started.

        There is a saved layout and a _LAYOUT_VERSION that quietly discards
        it when the version moves on, but nothing the user could reach --
        so a layout that ended up wrong (a dock torn off, a stray tab bar)
        could only be fixed by editing preferences by hand.
        """
        if QMessageBox.question(
                self, "Reset Panel Layout",
                "Put all panels back to their default positions?",
                QMessageBox.StandardButton.Reset
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Reset
        ) != QMessageBox.StandardButton.Reset:
            return
        # Applied now, not deferred to the next launch. Clearing the saved
        # layout and waiting was worse than useless: closeEvent saves the
        # current arrangement on the way out, so quitting immediately wrote
        # the same broken layout straight back over the cleared one and the
        # reset appeared to do nothing.
        default = getattr(self, "_default_window_state", None)
        if default is not None:
            self.restoreState(default)
            self._park_idle_dock_tabbars()
        s = app_settings()
        s.remove("windowState")
        s.remove("windowGeometry")
        s.remove("layoutVersion")
        s.sync()

    def dragEnterEvent(self, event):
        # A .scad opens; a mesh/image dropped anywhere but the editor (which
        # takes its own drops) goes into the current tab at its cursor.
        for url in event.mimeData().urls():
            path = url.toLocalFile()
            if path.endswith('.scad') or (
                    self._current_editor() is not None and statement_for(path, None)):
                event.acceptProposedAction()
                return
        event.ignore()

    def dropEvent(self, event):
        paths = [url.toLocalFile() for url in event.mimeData().urls()]
        editor = self._current_editor()
        if editor is not None:
            editor.insert_dropped_files([p for p in paths if not p.endswith('.scad')])
        for path in paths:
            if path.endswith('.scad'):
                self.open_file_by_path(path)
        event.acceptProposedAction()

    def _apply_word_wrap_to_tab(self, tab):
        from PySide6.QtWidgets import QPlainTextEdit
        enabled = self._act_word_wrap.isChecked()
        mode = QPlainTextEdit.LineWrapMode.WidgetWidth if enabled else QPlainTextEdit.LineWrapMode.NoWrap
        for editor in tab.views:
            editor.setLineWrapMode(mode)

    def _current_debugger_splitter_orientation(self):
        if self._debugger_dock.isFloating():
            return Qt.Orientation.Horizontal
        area = self.dockWidgetArea(self._debugger_dock)
        if area in (Qt.DockWidgetArea.LeftDockWidgetArea, Qt.DockWidgetArea.RightDockWidgetArea):
            return Qt.Orientation.Vertical
        return Qt.Orientation.Horizontal

    def _apply_debugger_splitter_orientation(self, orientation):
        self._debugger_pane.set_splitter_orientation(orientation)

    def _on_debugger_dock_location_changed(self, area):
        vertical = area in (Qt.DockWidgetArea.LeftDockWidgetArea, Qt.DockWidgetArea.RightDockWidgetArea)
        orientation = Qt.Orientation.Vertical if vertical else Qt.Orientation.Horizontal
        self._apply_debugger_splitter_orientation(orientation)

    def _on_debugger_top_level_changed(self, floating: bool):
        if floating:
            self._apply_debugger_splitter_orientation(Qt.Orientation.Horizontal)

    def _toggle_word_wrap(self, enabled: bool):
        for i in range(self._tabs.count()):
            tab = self._tabs.widget(i)
            if tab:
                self._apply_word_wrap_to_tab(tab)

    @staticmethod
    def _active_viewer_viewport():
        """If a data-viewer dialog is the active window, return its viewport."""
        from PySide6.QtWidgets import QApplication
        active = QApplication.activeWindow()
        if active is not None and hasattr(active, '_vp'):
            return active._vp
        return None

    def _target_viewport(self):
        """Whichever viewport a View-menu toggle/shortcut should affect: the
        active data-viewer dialog's, if one is focused, else the main
        window's. Every viewport (main window and data viewers alike) is a
        `Viewport` wrapping a `SceneRenderer`, so callers can always reach
        camera/display state via `vp._renderer....` regardless of which one
        this returns."""
        return self._active_viewer_viewport() or self._viewport

    def _toggle_spin(self, enabled: bool):
        self._target_viewport().set_spinning(enabled)

    #: While a demo's @projection is in charge of the projection, the
    #: Perspective preference from before it, which is what quitting saves.
    #: None once the user picks one themselves (menu, shortcut or button).
    _perspective_pref = None

    def _on_perspective_action(self, perspective: bool):
        self._perspective_pref = None
        self._toggle_perspective(perspective)

    def _toggle_perspective(self, perspective: bool):
        vp = self._target_viewport()
        if vp._ortho_locked:      # a 2D editor stays orthographic (#882)
            self._act_perspective.blockSignals(True)
            self._act_perspective.setChecked(not perspective)
            self._act_perspective.blockSignals(False)
            return
        vp._renderer.camera.orthographic = not perspective
        vp.refresh_perspective_icon()
        vp.update()

    def _on_viewport_perspective_toggled(self, perspective: bool):
        """The viewport's own upper-left toggle button was clicked --
        mirror the new state into the View menu's "Perspective" checkbox
        without re-triggering _toggle_perspective (which would just
        redundantly reassign camera.orthographic to the value the button
        already set)."""
        self._perspective_pref = None
        self._act_perspective.blockSignals(True)
        self._act_perspective.setChecked(perspective)
        self._act_perspective.blockSignals(False)

    #: The glasses button's icon for each stereo mode preference.
    _STEREO_ICONS = {"cross": "stereo-cross", "wall": "stereo-wall", "anaglyph-gray": "stereo",
                     "anaglyph-color": "stereo-color"}
    #: What the old combined "stereoMode" setting's values mean now. Its
    #: "anaglyph" was the same brightness composite as Grayscale Anaglyph.
    _OLD_STEREO_MODES = {"cross": "cross", "anaglyph": "anaglyph-gray",
                         "anaglyph-color": "anaglyph-color"}

    def _set_stereo(self, on: bool):
        """Stereo on or off (the toolbar's glasses, View > Stereo)."""
        self._stereo_on = bool(on)
        self._apply_stereo()

    def _apply_stereo(self):
        """Put the camera in the stereo mode the preference names, or none.
        Called on the toggle and on every preference change."""
        from belfryscad.window.preferences import STEREO_MODES
        mode = load_preference("viewport/stereoMode")
        if mode not in STEREO_MODES:
            mode = "cross"
        effective = mode if self._stereo_on else "off"
        vp = self._target_viewport()
        cam = vp._renderer.camera
        cam.stereo = effective in ("cross", "wall")
        cam.wall_eyed = effective == "wall"
        cam.anaglyph = effective.startswith("anaglyph")
        cam.anaglyph_style = "color" if effective == "anaglyph-color" else "gray"
        # A click has already flipped the action; set it from the state.
        self._act_stereo.setChecked(self._stereo_on)
        self._set_toolbar_icon(self._act_stereo, self._STEREO_ICONS[mode])
        key = self._act_stereo.shortcut().toString(QKeySequence.SequenceFormat.NativeText)
        self._act_stereo.setToolTip(
            f"Stereo: {STEREO_MODES[mode]} ({key}); change the mode in Preferences > Viewport")
        vp.update()

    def _toggle_axes(self, visible):
        vp = self._target_viewport()
        vp._renderer.show_axes = visible
        vp.update()

    def _toggle_edges(self, visible):
        vp = self._target_viewport()
        vp._renderer.show_edges = visible
        vp.update()

    def _toggle_torch(self, visible):
        """Shine an X-ray beam wherever the pointer is, leaving the rest of
        the model solid. Mouse tracking is already on, so Viewport's
        mouseMoveEvent feeds the beam position while this is enabled."""
        vp = self._target_viewport()
        vp._renderer.torch_on = visible
        if visible:
            # Start the beam under the pointer if it is already over the
            # viewport, so switching on does something visible immediately
            # rather than waiting for the first move.
            pos = vp.mapFromGlobal(QCursor.pos())
            if vp.rect().contains(pos):
                dpr = vp.devicePixelRatioF()
                vp._renderer.torch_centre = (pos.x() * dpr,
                                             (vp.height() - pos.y()) * dpr)
        vp.update()

    def _toggle_grid(self, visible):
        vp = self._target_viewport()
        vp._renderer.show_grid = visible
        vp.update()

    def _toggle_scale_markers(self, visible):
        vp = self._target_viewport()
        vp._renderer.show_scale_markers = visible
        vp.update()

    def _toggle_crosshairs(self, visible):
        vp = self._target_viewport()
        vp._renderer.show_crosshairs = visible
        vp.update()

    def _set_view(self, preset):
        self._target_viewport().set_view_preset(preset)

    def _font_size_target(self):
        """The console when it has focus (#1022), else the editor."""
        return self._console if self._console.hasFocus() else self._current_editor()

    def _font_size_increase(self):
        if t := self._font_size_target():
            t.step_font_size(1)

    def _font_size_decrease(self):
        if t := self._font_size_target():
            t.step_font_size(-1)

    def _font_size_reset(self):
        if t := self._font_size_target():
            size = (ConsoleWidget.DEFAULT_POINT_SIZE if t is self._console
                    else load_preference("editor/fontSize", int))
            t.step_font_size(size - t.font().pointSize())

    def _zoom_viewport(self, direction):
        self._target_viewport().zoom(direction)

    # ------------------------------------------------------------------
    # Window
    # ------------------------------------------------------------------

    def _bring_all_to_front(self):
        self.raise_()

    def _new_window(self):
        win = MainWindow()
        win.show()

    def _open_in_new_window(self):
        path, _ = QFileDialog.getOpenFileName(
            self, "Open in New Window", file_dialog_dir(), "OpenSCAD Files (*.scad);;All Files (*)"
        )
        if path:
            win = MainWindow()
            win.show()
            win.open_file_by_path(path)

    # ------------------------------------------------------------------
    # Selection
    # ------------------------------------------------------------------

    def _tab_owns_origin(self, tab, origin) -> bool:
        """Whether `origin` is the file `tab` is showing.

        A rendered tab's own top-level code reports under the temp copy the
        worker parsed, a library opened in a tab under its real path --
        the same pair the coverage overlay matches on, realpathed for the
        same reason (libshim's symlinked name must match the real file)."""
        if not origin:
            return False
        real = os.path.realpath(origin)
        for cand in (getattr(tab, "_last_parse_path", None), tab.file_path):
            if cand and os.path.realpath(cand) == real:
                return True
        return False

    def _step_selection_level(self, delta: int):
        """Walk the pick in (delta<0, toward the leaf) or out (delta>0,
        toward top level) through its call chain.

        Stepping into a frame whose file is not open opens it -- without
        rendering, since rendering it would replace the very geometry the
        selection belongs to. Installed libraries open read-only, so this
        reveals BOSL2's layers without offering to edit them.
        """
        orig_id = self._viewport._renderer.selected_id
        if orig_id is None:
            return
        levels = self._selection_levels(orig_id)
        if len(levels) < 2:
            return
        if self._selection_level is None:
            self._selection_level = self._default_selection_level(levels) or 0
        target = max(0, min(self._selection_level + delta, len(levels) - 1))
        if target == self._selection_level:
            return
        self._select_at_level(orig_id, levels, target)

    def _select_at_level(self, orig_id, levels, target: int):
        """Select `orig_id` at frame `target` of its call chain `levels`
        and show that line, opening its file (unrendered) if need be."""
        span = levels[target]
        if self._tab_for_origin(span.origin) is None:
            self.open_file_by_path(span.origin, render=False)
            if self._tab_for_origin(span.origin) is None:
                return                        # could not open it; stay put
        self._selection_level = target
        self._selection_level_id = orig_id
        self._on_selection_changed(orig_id)
        tab = self._tab_for_origin(span.origin)
        if tab is not None:
            idx = self._tabs.indexOf(tab)
            if idx >= 0:
                self._tabs.setCurrentIndex(idx)
            self.log(f"Selection: {os.path.basename(span.origin)}:{span.line}"
                     f"  (level {target + 1} of {len(levels)})")

    def _viewport_context_menu(self, pos, global_pos):
        """OpenSCAD's right-click in the view (#927): the call trace of the
        shape under the pointer, outermost call first. Choosing a line
        selects the shape at that level and shows the line, as stepping
        with Ctrl+Cmd+Up/Down does."""
        orig_id = self._viewport.pick_id_at(pos)
        levels = self._selection_levels(orig_id) if orig_id is not None else []
        if not levels:
            return
        menu = QMenu(self)
        # The user's own calls first; a library's frames (BOSL2's translate
        # and rotate wrappers, a dozen per shape) under one submenu, so the
        # list reads as the script does (#1157). Both outermost first.
        from belfryscad.window.library_manager import _library_dir
        lib = Path(os.path.realpath(_library_dir()))
        in_lib = [Path(os.path.realpath(s.origin)).is_relative_to(lib) for s in levels]
        library = QMenu("Library Calls", menu) if any(in_lib) and not all(in_lib) else None
        for i in reversed(range(len(levels))):
            act = (library if library is not None and in_lib[i] else menu).addAction(
                self._call_trace_label(levels[i]))
            act.triggered.connect(lambda _=False, i=i: self._pick_at_level(orig_id, levels, i))
            act.hovered.connect(lambda span=levels[i]: self._preview_trace_line(span))
        if library is not None:
            menu.addMenu(library)             # after the user's calls
        if menu.exec(global_pos) is None:
            # Dismissed: put back what the hovering replaced.
            selected = self._viewport._renderer.selected_id
            self._on_selection_changed(selected if selected is not None else -1)

    def _preview_trace_line(self, span):
        """Hovering a call trace entry highlights its call in the rendered
        tab, as OpenSCAD's does; a call in any other file shows nothing.
        The viewport lights everything that call built, so the entry shows
        what choosing it would select (#1123)."""
        self._viewport._renderer.selected_group = self._ids_under(span)
        self._viewport.update()
        rendered = self._rendered_tab
        if rendered is not None and self._tab_for_origin(span.origin) is rendered:
            s = _indexed_span(span, rendered)
            rendered.editor.set_selection(s.start_offset, s.end_offset)
        elif rendered is not None:
            rendered.editor.clear_selection()

    def _pick_at_level(self, orig_id, levels, target: int):
        self._viewport.set_selection(orig_id)
        self._selection_level_id = orig_id
        self._select_at_level(orig_id, levels, target)

    def _call_trace_label(self, span) -> str:
        """`name (where:line)`, as OpenSCAD labels a trace entry: the name
        read from the source at the span, a library file by its path in the
        libraries folder, the rendered script by its tab's name."""
        # Span offsets are UTF-8 bytes into the file as parsed: a tab's text
        # converts through _indexed_span, a file on disk is sliced as bytes,
        # CRLF and all. Read as text, each accented letter or CR before the
        # call shifted the name right, so "translate" showed as "ranslate"
        # or "?" (#1157).
        tab = self._tab_for_origin(span.origin)
        if tab is not None:
            s = _indexed_span(span, tab)
            head = tab.editor.toPlainText()[s.start_offset:s.start_offset + 200]
        else:
            try:
                with open(span.origin, "rb") as f:
                    f.seek(span.start_offset)
                    head = f.read(200).decode("utf-8", "replace")
            except OSError:
                head = ""
        m = re.match(r"[$A-Za-z_][\w$]*", head)
        name = m.group(0) if m else "?"
        from belfryscad.window.library_manager import _library_dir
        real, lib = Path(os.path.realpath(span.origin)), Path(os.path.realpath(_library_dir()))
        if real.is_relative_to(lib):
            where = f"library {real.relative_to(lib).as_posix()}"
        elif tab is not None:
            where = tab.display_name().rstrip("*").strip()
        else:
            where = real.name
        return f"{name} ({where}:{span.line})"

    def _selection_levels(self, orig_id):
        """The frames a pick can be stepped through, innermost first.

        The node's own span when the user wrote it, then every call frame
        behind it that names a file that exists -- library frames included,
        which is the point: a BOSL2 author stepping `cuboid` -> `attachable`
        -> `_attach_transform` is reading the layers that built the shape.

        Consecutive frames naming the same span collapse. A `cuboid()` call
        is 24 frames and several are the same line twice (BOSL2's own
        `translate` wrapper is a module too); stepping through duplicates
        would just feel broken.
        """
        node = self.id_to_node.get(orig_id)
        if node is None:
            return []
        levels = []
        rendered = self._rendered_tab
        if rendered is not None and self._tab_owns_origin(rendered, node.position.origin):
            levels.append(node.position)
        # getattr: an evaluator older than 1.21.0 has no chain (#450).
        for frame in getattr(node, "call_sites", ()) or ():
            if not frame.origin:
                continue
            last = levels[-1] if levels else None
            if (last is not None and last.origin == frame.origin
                    and last.start_offset == frame.start_offset):
                continue
            if self._tab_for_origin(frame.origin) is None and not os.path.exists(frame.origin):
                continue
            levels.append(frame)
        return levels

    def _ids_under(self, span) -> frozenset:
        """Every id built at `span` or under it: the bodies whose own node
        or call chain names that line. Choosing a module call's level
        selects them all, since an edit there moves them all (#1123)."""
        key = (span.origin, span.start_offset)
        return frozenset(
            i for i, n in self.id_to_node.items()
            if (n.position.origin, n.position.start_offset) == key
            or any((f.origin, f.start_offset) == key
                   for f in (getattr(n, "call_sites", ()) or ())))

    def _level_group(self, orig_id) -> frozenset:
        """`_ids_under` the level `orig_id` is selected at."""
        levels = self._selection_levels(orig_id)
        if not levels:
            return frozenset()
        level = (self._selection_level if self._selection_level_id == orig_id else None)
        if level is None:
            level = self._default_selection_level(levels) or 0
        return self._ids_under(levels[max(0, min(level, len(levels) - 1))])

    def _tab_for_origin(self, origin):
        """The open tab showing `origin`, or None."""
        if not origin:
            return None
        for tab in self._all_tabs():
            if self._tab_owns_origin(tab, origin):
                return tab
        return None

    def _default_selection_level(self, levels):
        """The last frame in the rendered script.

        Innermost-first, so the first one the rendered tab owns is the
        deepest line the user actually wrote -- their own call, not BOSL2's
        insides, even when a library file happens to be open.
        """
        rendered = self._rendered_tab
        if rendered is not None:
            for i, span in enumerate(levels):
                if self._tab_owns_origin(rendered, span.origin):
                    return i
        return 0 if levels else None

    def _span_at_level(self, orig_id, level=None):
        """(span, tab) for `orig_id` at `level`, or at its own default.

        Pure: it reads no shared state and writes none. Every scan over the
        id map must use this. `_selectable_span_for_id` mutating the stored
        level as a side effect of a *query* was how a level leaked between
        objects: `_apply_pending_reselect` walks every id looking for one
        span, and left the level set from whichever it happened to touch
        last. Carried onto the next pick it was silently clamped into that
        object's shorter list -- landing on the whole statement instead of
        the inner call, where there is no enclosing transform to merge with,
        so a drag stacked a wrapper instead of updating one.
        """
        levels = self._selection_levels(orig_id)
        if not levels:
            return None, None
        if level is None:
            level = self._default_selection_level(levels)
        idx = max(0, min(level if level is not None else 0, len(levels) - 1))
        span = levels[idx]
        tab = self._tab_for_origin(span.origin)
        if tab is None:
            return None, None
        return _indexed_span(span, tab), tab

    def _selectable_span_for_id(self, orig_id):
        """The span to highlight for the CURRENT pick, honouring any level
        the user has stepped to, and the tab that owns it.

        The level belongs to the id it was stepped on, so a different pick
        starts at that pick's own default.
        """
        if orig_id != self._selection_level_id:
            self._selection_level_id = orig_id
            self._selection_level = None
        return self._span_at_level(orig_id, self._selection_level)

    def _editable_span_for_id(self, orig_id):
        """The span a gizmo or a nudge may rewrite, or None.

        Everything `_selectable_span_for_id` finds, minus anything in a
        read-only tab. An installed library opens read-only, so stepping
        into BOSL2 shows you the line without offering to change it --
        until you untick Edit > Read Only, which is the deliberate act that
        makes a library editable.
        """
        span, tab = self._selectable_span_for_id(orig_id)
        if span is None or tab is None or tab.editor.isReadOnly():
            return None
        return span

    def _all_tabs(self):
        return [self._tabs.widget(i) for i in range(self._tabs.count())]

    def _on_selection_changed(self, orig_id: int):
        rendered = self._rendered_tab
        if rendered is None:
            return
        renderer = self._viewport._renderer
        if orig_id < 0:
            renderer.selected_group = frozenset()
            self._viewport.update()
            rendered.editor.clear_selection()
            return
        span, tab = self._selectable_span_for_id(orig_id)
        renderer.selected_group = self._level_group(orig_id)
        self._viewport.update()
        if span is None:
            rendered.editor.clear_selection()
            self._viewport.set_selection_editable(False)
            return
        tab.editor.set_selection(span.start_offset, span.end_offset)
        if tab is not rendered:
            rendered.editor.clear_selection()
        # Read-only (an installed library) selects but does not edit.
        self._viewport.set_selection_editable(not tab.editor.isReadOnly())
        self._viewport.set_selection_extrudable(*self._extrude_state(span, tab))

    # ------------------------------------------------------------------
    # Translate gizmo commit
    # ------------------------------------------------------------------

    _VALUE_NUDGE_RENDER_DELAY_MS = 400
    # (selected id, text after the last gizmo edit, the node's offset in
    # it) until that edit's render lands; see `_gizmo_target`.
    _gizmo_followup = None

    def _on_value_nudge_status(self, text: str):
        """Show, or clear, the armed-value message. Arming changes what the
        arrow keys do and marks nothing else in the window, so it has to
        say so somewhere."""
        if text:
            self.statusBar().showMessage(text)
        else:
            self.statusBar().clearMessage()

    _VALUE_EVAL_TIMEOUT_S = 60

    def _replace_with_value(self, tab, name: str, start: int, end: int):
        """Replace a top-level assignment's computed expression with the
        literal it evaluates to, so Edit as... can work on it (#932).

        The value is read by running the script once more with
        `$<probe> = name;` appended and reading it back from
        Evaluator.dyn, as Python values rather than echo() text, which
        does not escape strings. Numbers are rounded to 6 significant
        digits, as Edit as... writes them. No geometry is built. Runs on the UI thread, which also keeps a
        render from starting alongside it.
        """
        if self._render_busy():
            self.statusBar().showMessage("Wait for the render to finish, then try again.", 5000)
            return
        from openscad_cpp_evaluator import CancelSignal, Evaluator
        from belfryscad.export_name import seed_params
        from belfryscad.scad_literals import is_literal_value, rounded, scad_literal_block
        probe = "$__belfryscad_value__"
        text = tab.editor.toPlainText()
        out: list[str] = []
        cancel = CancelSignal()
        timer = threading.Timer(self._VALUE_EVAL_TIMEOUT_S, cancel.request)
        tmp = None
        QApplication.setOverrideCursor(cursors.shape(Qt.CursorShape.WaitCursor))
        try:
            tmp = scad_temp.write_temp_scad(f"{text}\n{probe} = {name};\n",
                                            near=tab.resolve_near or tab.file_path)
            ev = Evaluator(echo_fn=out.append, cancel_signal=cancel)
            timer.start()
            ev.evaluate(tmp, seed_params(self._viewport_params(), tab.file_path), generate=False)
            value = ev.dyn.get(probe)
        except Exception as e:      # noqa: BLE001 -- reported, not raised
            self.log(f"Replace with Value: '{name}' could not be evaluated: {e}")
            return
        finally:
            timer.cancel()
            QApplication.restoreOverrideCursor()
            scad_temp.remove(tmp)
        if value is None:
            self.log(f"Replace with Value: '{name}' is undef; left as it is.")
            return
        if not is_literal_value(value):
            self.log(f"Replace with Value: '{name}' holds a function, object or range, "
                     "which has no literal form; left as it is.")
            return
        indent = re.match(r"[ \t]*", text[text.rfind("\n", 0, start) + 1:]).group()
        tab.editor.replace_text(start, end, scad_literal_block(rounded(value), indent))
        # An unknown function or bad index only warns, and leaves an undef
        # in the value; say so, rather than let it pass as the real thing.
        warnings = [m for m in out if m.startswith(("WARNING", "ERROR"))]
        if warnings:
            for m in warnings:
                self.log(scad_temp.name_in(m, tmp, str(tab.file_path or "the unsaved script")))
            self.log(f"Replace with Value: the run warned, so check the new value of "
                     f"'{name}'. Undo puts the expression back.")

    def _on_value_nudged(self, tab, start: int, end: int, new_text: str):
        """Apply one armed-nudge step: rewrite the span, then re-render.

        One undo entry per step, merged with the previous one (`merge_id`)
        so holding an arrow key is a single undo rather than forty.

        The render is debounced: a nudge is meant to be repeated, and a
        full render per keystroke is unusable on a real model. Same idea as
        the Customizer's own debounce, but shorter -- an arrow key repeats
        faster than a person edits a field.
        """
        source = tab.editor.toPlainText()
        if end > len(source):
            return
        new_source = source[:start] + new_text + source[end:]
        self._stack_for(tab).push(_GizmoCmd(
            tab, tab.editor, source, new_source, lambda: None,
            start, lambda _offset: None,
            merge_id=1004, label="Adjust Value", viewport=self._viewport,
        ))
        tab.views.active.arm_value_nudge((start, start + len(new_text)))
        self._value_nudge_tab = tab
        self._value_nudge_timer.start(self._VALUE_NUDGE_RENDER_DELAY_MS)

    def _gizmo_target(self):
        """`(source, span_start)` of the selected, editable node a gizmo drag
        applies to, with its tab brought to the front; or None."""
        if not self._rendered_tab:
            return None
        orig_id = self._viewport._renderer.selected_id
        if orig_id is None:
            return None
        followup = self._gizmo_followup
        if (followup is not None and followup[0] == orig_id
                and followup[1] == self._rendered_tab.editor.toPlainText()):
            # A drag released before the last one's render landed (#838):
            # the id map still describes the text before that edit, and
            # the render under way has already moved the parse path, so
            # the node is found where that edit left it instead.
            return followup[1], followup[2]
        span = self._editable_span_for_id(orig_id)
        if span is None:
            return None

        if self._current_tab() is not self._rendered_tab:
            idx = self._tabs.indexOf(self._rendered_tab)
            if idx >= 0:
                self._tabs.setCurrentIndex(idx)
        return self._rendered_tab.editor.toPlainText(), span.start_offset

    def _extrude_state(self, span, tab):
        """`(extrudable, centered)` for the selection. The extrude tools
        apply to a 2D shape, and to one already inside a `linear_extrude` --
        whose body is 3D, but whose height they edit; `centered` is that
        extrude's `center`, which the drag preview needs."""
        source = tab.editor.toPlainText()
        if self._viewport._renderer.selected_is_2d():
            return True, False
        if find_extrude_call(source, span.start_offset) is None:
            return False, False
        return True, extrude_is_centered(source, span.start_offset)

    def _on_extrude_committed(self, dz: float, centered: bool):
        """Wrap the selected 2D shape in `linear_extrude`, or change the
        height of the one it is in. See `scad_format.extrude_edit`."""
        target = self._gizmo_target()
        if target is None:
            return
        source, start = target
        edit = extrude_edit(source, start, dz, centered)
        if edit is None:
            self.statusBar().showMessage(
                "Extrude: drag up -- an extrusion needs a positive height.", 4000)
            return
        new_source, new_node_start = edit
        self._stack_for(self._rendered_tab).push(_GizmoCmd(
            self._rendered_tab, self._rendered_tab.editor, source, new_source,
            self._render_after_drag(), new_node_start, self._restore_selection_after_gizmo,
            merge_id=1005, label="Extrude", viewport=self._viewport,
        ))

    def _commit_transform(self, name: str, keyword: str, fill: str,
                          amounts, mode: str, label: str, merge_id: int,
                          pivot: bool = False):
        """Wrap or update a `name(...)` transform around the selected node.

        One implementation for translate/rotate/scale, which differed only
        in the op name, the identity, and whether a drag adds to an
        existing component or multiplies it (`mode`).

        The wrapper is found by parsing backwards from the span
        (`find_transform_chain`) rather than matching a regex, and a new one
        goes OUTSIDE anything already wrapping the node so a world-aligned
        handle tells the truth (#452, #453).

        Components keep their own text: a number is recomputed, an
        expression has the adjustment appended (`wall/2` -> `wall/2 + 1`),
        so a parametric model keeps its relationships instead of being
        overwritten with a constant or gaining a wrapper per drag.

        `pivot`: turn or scale about the selection's centre, as the drag
        preview does, not the origin (#838). The edit itself is
        `scad_format.transform_edit`.
        """
        target = self._gizmo_target()
        if target is None:
            # No edit, so no render to drop the held drag preview.
            self._viewport._renderer.held_model = None
            return
        source, start = target

        new_source, new_node_start = transform_edit(
            source, start, name, keyword, fill, amounts, mode,
            self._gizmo_pivot() if pivot else None)
        self._gizmo_followup = (self._viewport._renderer.selected_id, new_source,
                                _shifted_offset(source, new_source, start))

        self._stack_for(self._rendered_tab).push(_GizmoCmd(
            self._rendered_tab, self._rendered_tab.editor, source, new_source,
            self._render_after_drag(), new_node_start, self._restore_selection_after_gizmo,
            merge_id=merge_id, label=label, viewport=self._viewport,
        ))

    def _render_after_drag(self):
        """The render a drag's undo step runs. Its first run is the drag
        itself: with Design > Preview After Drag off, that one is skipped
        and the moved part stays held on screen (#838) -- consecutive drags
        already find the part where the last edit left it, render or no
        render (_gizmo_followup). Undo and Redo always preview, so the view
        never shows a part where the code no longer puts it."""
        first = [True]

        def render():
            if first[0] and not self._act_preview_after_drag.isChecked():
                first[0] = False
                self.statusBar().showMessage(
                    "Drag applied. Press F5 to preview (Design > Preview After Drag is off).")
                return
            first[0] = False
            self._render()
        return render

    def _restore_selection_after_gizmo(self, edit_start: int):
        """Ask for the edited statement's body back once the render lands.

        `edit_start` is where the edit BEGAN, not where the node is
        predicted to end up. Predicting the exact offset does not survive
        the body's span changing level between renders: a body attributed
        to its statement before the edit can be attributed to the call
        inside it afterwards, which lands a wrapper's width later. That was
        the residual "still deselects" -- the request was 24 characters
        short of the span that actually appeared.

        Tied to the render this edit started; an older one carries the id
        map from before it (see `_apply_pending_reselect`).
        """
        self._pending_reselect = (self._render_id, edit_start)

    def _apply_pending_reselect(self, render_id=None):
        """Re-select the edited statement's body, now that the ids are new.

        Matched by REGION, not by a predicted offset: the first body whose
        editable span starts at or after where the edit began. A body's span
        can change level between renders -- attributed to its statement
        before the edit and to the call inside it afterwards, a wrapper's
        width later -- so an exact offset misses. Bodies are ordered by
        position, so the first one at or after the edit is the statement
        that was edited.

        Spans are the EDITABLE ones, not the producing nodes': for
        library-built geometry those are in another file entirely
        (#450, #451).
        """
        pending = self._pending_reselect
        if pending is None:
            return
        want_render, edit_start = pending
        if render_id is not None and render_id < want_render:
            return          # an older render; leave it pending for the right one
        self._pending_reselect = None

        # Every level of every id, not only its default: a drag of a module
        # call edits the call, and its bodies' default level is a line inside
        # the module, so the default alone lost the selection (#1123).
        best = None
        for orig_id in self.id_to_node:
            for level in range(len(self._selection_levels(orig_id))):
                # Non-mutating: a scan must not leave the level set from
                # whichever id it happened to touch last.
                span, tab = self._span_at_level(orig_id, level)
                if span is None or tab is None or tab.editor.isReadOnly():
                    continue
                if span.start_offset >= edit_start and (best is None
                                                        or span.start_offset < best[1]):
                    best = (orig_id, span.start_offset, span, tab, level)

        if best is None:
            self._viewport.set_selection(None)
            if self._rendered_tab:
                self._rendered_tab.editor.clear_selection()
            self._viewport.update()
            return

        orig_id, _start, span, tab, level = best
        self._selection_level_id = orig_id
        self._selection_level = level
        self._viewport.set_selection(orig_id)
        self._viewport._renderer.selected_group = self._level_group(orig_id)
        # Refreshed here too: otherwise it keeps whatever the last CLICK
        # set, so the tools could stay hidden for a selection that is now
        # editable, or shown for one that is not.
        self._viewport.set_selection_editable(not tab.editor.isReadOnly())
        self._viewport.set_selection_extrudable(*self._extrude_state(span, tab))
        if self._rendered_tab:
            self._rendered_tab.editor.set_selection(span.start_offset, span.end_offset)
        self._viewport.update()

    def _on_translate_committed(self, dx: float, dy: float, dz: float):
        self._commit_transform("translate", "v", "0", (dx, dy, dz), "add",
                               "Translate", 1001)

    def _on_rotate_committed(self, axis: int, angle_deg: float):
        amounts = [0.0, 0.0, 0.0]
        amounts[axis] = angle_deg
        self._commit_transform("rotate", "a", "0", amounts, "add", "Rotate", 1002,
                               pivot=True)

    def _on_scale_committed(self, axis: int, factor: float, uniform: bool):
        amounts = [factor] * 3 if uniform else [1.0, 1.0, 1.0]
        if not uniform:
            amounts[axis] = factor
        self._commit_transform("scale", "v", "1", amounts, "mul", "Scale", 1003,
                               pivot=True)

    def _gizmo_pivot(self):
        """The world point the rotate/scale preview pivots about: the
        selection's bounding-box centre (`Renderer._rotation_model`), flat
        on z=0 for a 2D shape, whose slab is drawing only."""
        renderer = self._viewport._renderer
        bbox = renderer._selected_buffer_bbox()
        if bbox is None:
            return None
        c = [float(v) for v in bbox[0]]
        if renderer.selected_is_2d():
            c[2] = 0.0
        return c

    # ------------------------------------------------------------------
    # Coordinate display
    # ------------------------------------------------------------------

    def show_clicked_coords(self, x, y, z):
        self._coord_label.setText(f"x: {x:.3f}  y: {y:.3f}  z: {z:.3f}")
