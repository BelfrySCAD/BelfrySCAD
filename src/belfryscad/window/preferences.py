import json
import os
import shutil
from pathlib import Path

import numpy as np

from PySide6.QtWidgets import (
    QDialog, QFormLayout, QHBoxLayout, QVBoxLayout, QWidget, QTabWidget,
    QComboBox, QDoubleSpinBox, QSpinBox, QCheckBox, QDialogButtonBox, QLabel, QSlider,
    QPushButton, QLineEdit, QListWidget, QListWidgetItem, QColorDialog, QMessageBox,
    QFileDialog, QSplitter, QApplication, QScrollArea, QFrame,
)
from PySide6.QtGui import QFont, QFontDatabase, QColor, QDesktopServices
from PySide6.QtCore import QSettings, Qt, QTimer, Signal, QUrl
from belfryscad.settings import app_settings

from belfryscad.window.color_themes import (
    COLOR_THEMES, DEFAULT_COLOR_THEME, all_themes, is_builtin,
    load_custom_themes, save_custom_themes, unique_theme_name, THEME_COLOR_KEYS,
)
from belfryscad.window.viewport import Viewport
from belfryscad.window.data_viewer_path import _diamond_faces
from belfryscad.window.data_viewer_common import (
    _dodecahedron_faces,
    _lit_marker_triangles,
)
from belfryscad.window.ai_secrets import get_api_key, set_api_key, delete_api_key
from belfryscad.window.ai_providers import (
    PRESETS, base_url_key, list_model_capabilities, list_models, model_key,
    preset_for,
)
from belfryscad.window.ai_cli import CLI_PATH_KEY
from belfryscad.window import ai_external, ai_log
from belfryscad.window.ai_setup import (SETUP_STEPS, WIKI_URL, claude_route, friendly_error,
                                        list_anthropic_models, check_connection)
from belfryscad.window.ai_copilot_cli import (
    CLI_PATH_KEY as COPILOT_CLI_PATH_KEY, find_copilot_cli,
)


# id -> (label, settings key, PATH lookup). PATH lookup is deliberately not
# the find_*_cli() the app uses: those prefer the configured path, and this
# page has to report the two separately to say which one wins.
_CLI_SERVICES = {
    "anthropic": ("Claude CLI:", CLI_PATH_KEY,
                  lambda: shutil.which("claude"), "claude CLI"),
    # Verified, not just located: AWS ships a `copilot` too, so a plain
    # which() would happily report the wrong tool as found.
    "copilot": ("Copilot CLI:", COPILOT_CLI_PATH_KEY,
                lambda: _which_github_copilot(), "GitHub Copilot CLI"),
}


def _which_github_copilot() -> str | None:
    from belfryscad.window.ai_copilot_cli import _is_github_copilot
    found = shutil.which("copilot")
    return found if found and _is_github_copilot(found) else None

#: Preferences > Viewport > Stereo mode: what the Stereo toggle turns on.
STEREO_MODES = {
    "cross": "Cross-eyed Stereo",
    "wall": "Wall-eyed Stereo",
    "anaglyph-gray": "Grayscale Anaglyph",
    "anaglyph-color": "Color Anaglyph",
}

_DEFAULTS = {
    "editor/fontFamily": "Menlo",
    "editor/fontSize": 13,
    "editor/indentSize": 4,
    "docs/fontSize": 0,          # 0 = follow the application default
    "editor/showColumnGuide": True,
    "editor/columnGuide": "80",
    "viewport/stereoMode": "cross",     # a key of STEREO_MODES
    "viewport/viewerIPD": 65.0,         # mm — interpupillary distance
    "viewport/viewerScreenDist": 600.0, # mm — eye-to-screen distance
    "viewport/stereoDepthScale": 0.75,  # comfort trim multiplier
    # What each eye's brightness is drawn in by Grayscale Anaglyph, tuned
    # to the user's glasses in AnaglyphCalibrationDialog.
    "viewport/anaglyphLeftColor": "#ff0000",
    "viewport/anaglyphRightColor": "#00ffff",
    "viewport/colorTheme": DEFAULT_COLOR_THEME,
    "viewport/keepMinuendColor": False,  # difference() cut faces keep the minuend's colour
    # The 3D views' orientation aids (#881): the clickable cube in the
    # top-right corner, OpenSCAD's small reference axes in the lower-left,
    # or both.
    "viewport/orientationIndicator": "both",
    "colorThemes/custom": "{}",  # JSON-encoded {name: {background, object, axes, unselected_vertex}}
    "ai/activeProvider": "openai",
    "ai/claudeCliPath": "",   # empty -> look on PATH
    # One object per disconnected piece in 3MF/AMF/OBJ/PLY/VRML/X3D. Off
    # matches OpenSCAD, which writes one object however many pieces a model
    # is in; on was the only behaviour until issue #319, where a slicer
    # listed a multiboard tile's every hole separately.
    "export/splitComponents": False,
    # "multi" writes one object per colour, for a slicer to assign to
    # filaments; "single" welds the model into one solid. Defaults to
    # multi, which is what every export did before the question was asked.
    "export/printType": "multi",
    # PDF (2D) page setup. The ruler and its caption are what make a
    # printed page a measuring tool rather than a plot, so they are on --
    # that is OpenSCAD's default too, and the reason the format exists.
    "export/pdfPaperSize": "a4",
    "export/pdfOrientation": "portrait",
    "export/pdfShowScale": True,
    "export/pdfShowGrid": False,
    # Design > Send to Slicer: a belfryscad.slicers id, "system" (the
    # desktop's default app for .3mf) or "custom" (print/slicerPath). Empty
    # until the first send, which asks.
    "print/slicer": "",
    "print/slicerPath": "",
    # Down arrow on the LAST line appends a new one. A deliberate
    # convenience, off by default: every other editor stops at the end of
    # the file, and a document that grows while you navigate it surprised a
    # user into filing issue #378.
    "editor/appendLineOnDownArrow": False,
    "editor/highlightCurrentLine": True,
    # Comment / Uncomment / Toggle Comment, as VS Code's
    # editor.comments.insertSpace and editor.comments.ignoreEmptyLines (#830).
    "editor/commentInsertSpace": True,
    "editor/commentIgnoreEmptyLines": True,
    # Typing (, [, { or " adds its closer, as VS Code does. Off: as many
    # people dislike it as rely on it (#830).
    "editor/autoCloseBrackets": False,
    # Indent with tab characters rather than spaces (#840).
    "editor/indentWithTabs": False,
    # A file opened from the desktop (double-click, "open with") goes to
    # the running BelfrySCAD as a new tab, instead of starting another one.
    # Read once at launch, in main.py, before any window exists.
    "app/openInRunningInstance": True,
    "app/checkForUpdates": True,
    # The Welcome window at startup, when no file was named to open.
    "app/showWelcome": True,
    # Reopen the files that were open at the last quit, when none was named
    # on the command line (#880).
    "app/reopenFiles": False,
    # The Customizer's "Automatic update" box (#397): a field change renders
    # 2s later. Off keeps the write-back and leaves rendering to F6.
    "customizer/autoUpdate": True,
    # The coverage overlay tints uncovered spans red; this also tints the
    # covered ones green, so "ran" and "no data" are told apart. A display
    # taste, so persisted -- unlike the coverage toggles themselves.
    "coverage/tintCovered": True,
    # The format of the last export, which File > Quick Export reuses.
    # Empty until something has been exported.
    "export/lastFormat": "",
    # The folder the last export went to, and the design it was exported
    # from ("" for an unsaved one): exporting that design again starts
    # there instead of beside the design (#863).
    "export/lastDir": "",
    "export/lastSource": "",
    # Keyboard shortcuts changed in Preferences > Keyboard, as JSON
    # {command id: key, or "" for none}; see window/shortcuts.py.
    "shortcuts/overrides": "{}",
    "export/stlAscii": False,
    "export/svgFill": False,
    "export/svgStrokeWidth": 0.35,
    # Render a file as soon as it is opened. Off lets a file that hangs or
    # floods the renderer be opened to fix it (#554).
    "render/onOpen": True,
    # Stop a render at this many warnings; 0 never. Design > Stop on First
    # Warning is the quick switch for 1 (#554).
    "render/stopAfterWarnings": 0,
}

def parse_guide_columns(value) -> list[int]:
    """Column numbers out of a preference like `"67, 100"`.

    Tolerant on purpose: this is a free-text field someone types into, so a
    half-finished `"67, "` has to keep drawing the 67 rather than blanking
    the guide while they reach for the next digit. Junk, duplicates and
    anything outside 1..300 are dropped; the result is sorted.

    Accepts a bare int too, which is what a settings file written before
    this was a list still holds.
    """
    out = set()
    for piece in str(value).replace(";", ",").split(","):
        piece = piece.strip()
        if not piece.isdigit():
            continue
        col = int(piece)
        if 1 <= col <= 300:
            out.add(col)
    return sorted(out)


def load_preference(key, type_=None):
    s = app_settings()
    default = _DEFAULTS[key]
    if type_ is not None:
        return s.value(key, default, type=type_)
    return s.value(key, default)


def save_preferences(values: dict):
    s = app_settings()
    for k, v in values.items():
        s.setValue(k, v)


class PreferencesDialog(QDialog):
    """Every control saves and applies its value immediately on change —
    there's no OK/Cancel, just a Close button.

    Non-modal (`.show()`, not `.exec()`) -- any Qt-modal state, via
    `QDialog.exec()`, suppresses the main window's cross-window View-menu
    shortcuts (Cmd+0-9 view presets etc, even with `ApplicationShortcut`
    context) for whichever `Viewport` a modal dialog embeds or gates
    access to. The `Viewport` inside `ColorThemeManagerDialog` (opened
    from this dialog's Color Theme dropdown) hit exactly this: its own
    shortcuts didn't fire while nested inside this dialog's modal loop.
    Confirmed via `feedback_qt_modal_vs_menubar_shortcuts` (this session's
    memory) that the same issue was already hit and fixed for the
    data-viewer "Edit as..." editors the identical way -- dropping
    modality is the only fix that actually worked there, not picking a
    different modality flavor or shortcut context. Nothing here needs
    real Qt modality: every control saves+applies live, and interacting
    with the main window while this is open is harmless."""

    def __init__(self, parent=None, on_change=None):
        super().__init__(parent)
        self.setWindowTitle("Preferences")
        self.setMinimumWidth(360)
        self._on_change = on_change

        s = app_settings()

        outer = QVBoxLayout(self)
        outer.setSpacing(12)
        outer.setContentsMargins(20, 20, 20, 20)

        tabs = QTabWidget()
        outer.addWidget(tabs)

        # --- Editor tab ---
        editor_tab = QWidget()
        form = QFormLayout(editor_tab)
        form.setSpacing(8)

        # Font family
        self._font_family = QComboBox()
        # Every monospaced family actually installed, not a hand-kept list
        # of eight names -- see font_list.fixed_pitch_families (#504).
        from belfryscad.window.font_list import fixed_pitch_families
        filtered = list(fixed_pitch_families()) or [
            QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()]
        # Add current value even if not in the preset list
        current_family = s.value("editor/fontFamily", _DEFAULTS["editor/fontFamily"])
        if current_family not in filtered:
            filtered.insert(0, current_family)
        self._font_family.addItems(filtered)
        idx = self._font_family.findText(current_family)
        if idx >= 0:
            self._font_family.setCurrentIndex(idx)
        self._font_family.currentTextChanged.connect(
            lambda v: self._emit("editor/fontFamily", v)
        )
        form.addRow("Font:", self._font_family)

        # Font size
        self._font_size = QSpinBox()
        self._font_size.setRange(8, 30)
        self._font_size.setSuffix(" pt")
        self._font_size.setValue(s.value("editor/fontSize", _DEFAULTS["editor/fontSize"], type=int))
        self._font_size.valueChanged.connect(lambda v: self._emit("editor/fontSize", v))
        form.addRow("Font size:", self._font_size)

        # Indent size
        self._indent_size = QSpinBox()
        self._indent_size.setRange(1, 8)
        self._indent_size.setSuffix(" spaces")
        self._indent_size.setValue(s.value("editor/indentSize", _DEFAULTS["editor/indentSize"], type=int))
        self._indent_size.valueChanged.connect(lambda v: self._emit("editor/indentSize", v))
        form.addRow("Indent size:", self._indent_size)
        self._indent_tabs = QCheckBox("Indent with tabs")
        self._indent_tabs.setChecked(
            s.value("editor/indentWithTabs", _DEFAULTS["editor/indentWithTabs"], type=bool))
        self._indent_tabs.setToolTip(
            "Tab, Indent and new lines write tab characters, one per level.\n"
            "A tab is shown as wide as the indent size. Existing indents are kept as written.")
        self._indent_tabs.toggled.connect(lambda v: self._emit("editor/indentWithTabs", bool(v)))
        form.addRow("", self._indent_tabs)

        # Down arrow past the last line
        self._append_line_down = QCheckBox("Down arrow at the last line adds a new line")
        self._append_line_down.setChecked(
            s.value("editor/appendLineOnDownArrow",
                    _DEFAULTS["editor/appendLineOnDownArrow"], type=bool))
        self._append_line_down.setToolTip(
            "Off (the default) stops at the end of the file, as other editors do.\n"
            "Selecting with Shift+Down stops there either way.")
        self._append_line_down.toggled.connect(
            lambda v: self._emit("editor/appendLineOnDownArrow", bool(v)))
        form.addRow("Cursor:", self._append_line_down)

        self._highlight_line = QCheckBox("Highlight the current line")
        self._highlight_line.setChecked(
            s.value("editor/highlightCurrentLine",
                    _DEFAULTS["editor/highlightCurrentLine"], type=bool))
        self._highlight_line.toggled.connect(
            lambda v: self._emit("editor/highlightCurrentLine", bool(v)))
        form.addRow("", self._highlight_line)

        self._comment_space = QCheckBox("Comment adds a space after //")
        self._comment_space.setChecked(
            s.value("editor/commentInsertSpace", _DEFAULTS["editor/commentInsertSpace"], type=bool))
        self._comment_space.setToolTip("Uncomment then takes that one space off too, when it is there.")
        self._comment_space.toggled.connect(
            lambda v: self._emit("editor/commentInsertSpace", bool(v)))
        form.addRow("Comments:", self._comment_space)

        self._comment_skip_empty = QCheckBox("Comment leaves blank lines alone")
        self._comment_skip_empty.setChecked(
            s.value("editor/commentIgnoreEmptyLines",
                    _DEFAULTS["editor/commentIgnoreEmptyLines"], type=bool))
        self._comment_skip_empty.toggled.connect(
            lambda v: self._emit("editor/commentIgnoreEmptyLines", bool(v)))
        form.addRow("", self._comment_skip_empty)

        self._auto_close = QCheckBox("Typing a bracket or quote adds its closer")
        self._auto_close.setChecked(
            s.value("editor/autoCloseBrackets", _DEFAULTS["editor/autoCloseBrackets"], type=bool))
        self._auto_close.setToolTip(
            "Typing the closer then steps over it, Backspace deletes both,\n"
            "and an opener typed over a selection wraps it.")
        self._auto_close.toggled.connect(
            lambda v: self._emit("editor/autoCloseBrackets", bool(v)))
        form.addRow("Typing:", self._auto_close)

        # Second launch with a file: hand it to the running instance
        self._single_instance = QCheckBox("A file opened from the desktop goes to the running BelfrySCAD as a new tab")
        self._single_instance.setChecked(
            s.value("app/openInRunningInstance",
                    _DEFAULTS["app/openInRunningInstance"], type=bool))
        self._single_instance.setToolTip(
            "Off starts a separate BelfrySCAD for every file, as OpenSCAD does.\n"
            "Takes effect the next time BelfrySCAD starts.")
        self._single_instance.toggled.connect(
            lambda v: self._emit("app/openInRunningInstance", bool(v)))
        form.addRow("Opening files:", self._single_instance)

        # Once a day at startup; Help > Check for Updates... works either way
        self._check_updates = QCheckBox("Check for a new release when BelfrySCAD starts")
        self._check_updates.setChecked(
            s.value("app/checkForUpdates", _DEFAULTS["app/checkForUpdates"], type=bool))
        self._check_updates.setToolTip(
            "At most once a day, asks GitHub for the latest release and says\n"
            "so only if it is newer. Help > Check for Updates... works either way.")
        self._check_updates.toggled.connect(
            lambda v: self._emit("app/checkForUpdates", bool(v)))
        form.addRow("Updates:", self._check_updates)

        # The Welcome window's own "Show this window at startup" box
        self._show_welcome = QCheckBox("Show the Welcome window when BelfrySCAD starts without a file")
        self._show_welcome.setChecked(
            s.value("app/showWelcome", _DEFAULTS["app/showWelcome"], type=bool))
        self._show_welcome.setToolTip("Help > Welcome Screen... opens it either way.")
        self._show_welcome.toggled.connect(
            lambda v: self._emit("app/showWelcome", bool(v)))
        form.addRow("Startup:", self._show_welcome)

        self._reopen_files = QCheckBox("Reopen the files that were open when BelfrySCAD last quit")
        self._reopen_files.setChecked(
            s.value("app/reopenFiles", _DEFAULTS["app/reopenFiles"], type=bool))
        self._reopen_files.setToolTip(
            "Only when BelfrySCAD starts without a file to open. Untitled tabs\n"
            "and files that no longer exist are not reopened.")
        self._reopen_files.toggled.connect(
            lambda v: self._emit("app/reopenFiles", bool(v)))
        form.addRow("", self._reopen_files)

        self._tint_covered = QCheckBox("Coverage overlay also tints covered spans green")
        self._tint_covered.setChecked(
            s.value("coverage/tintCovered", _DEFAULTS["coverage/tintCovered"], type=bool))
        self._tint_covered.setToolTip("Off: only spans that never ran are marked (red).")
        self._tint_covered.toggled.connect(lambda v: self._emit("coverage/tintCovered", bool(v)))
        form.addRow("Coverage:", self._tint_covered)

        # Column guide
        guide_row = QHBoxLayout()
        guide_row.setSpacing(6)
        self._show_guide = QCheckBox("Show at column")
        self._show_guide.setChecked(s.value("editor/showColumnGuide", _DEFAULTS["editor/showColumnGuide"], type=bool))
        # Free text rather than a spin box: one guide is the common case but
        # not the only one -- 67 is where a BOSL2 example stops fitting beside
        # its image, 100 is a comment-width cap, and both are worth seeing.
        self._guide_column = QLineEdit()
        self._guide_column.setText(str(s.value(
            "editor/columnGuide", _DEFAULTS["editor/columnGuide"])))
        self._guide_column.setPlaceholderText("80")
        self._guide_column.setToolTip(
            "One column, or several separated by commas: 67, 100")
        self._guide_column.setMaximumWidth(120)
        self._guide_column.setEnabled(self._show_guide.isChecked())
        self._show_guide.toggled.connect(self._guide_column.setEnabled)
        self._show_guide.toggled.connect(lambda v: self._emit("editor/showColumnGuide", v))
        self._guide_column.textChanged.connect(
            lambda v: self._emit("editor/columnGuide", v))
        guide_row.addWidget(self._show_guide)
        guide_row.addWidget(self._guide_column)
        guide_row.addStretch()
        form.addRow("Column guide:", guide_row)

        tabs.addTab(editor_tab, "Editor")

        # --- Viewport tab ---
        viewport_tab = QWidget()
        vp_form = QFormLayout(viewport_tab)
        vp_form.setSpacing(8)

        self._stereo_mode = QComboBox()
        for key, label in STEREO_MODES.items():
            self._stereo_mode.addItem(label, key)
        current_mode = s.value("viewport/stereoMode", _DEFAULTS["viewport/stereoMode"])
        self._stereo_mode.setCurrentIndex(max(0, self._stereo_mode.findData(current_mode)))
        self._stereo_mode.setToolTip(
            "What View > Stereo (the toolbar's glasses) shows.\n"
            "Cross-eyed and wall-eyed put the two eyes' views side by side, swapped for cross-eyed.\n"
            "The anaglyphs need red/blue or red/cyan glasses; the color one needs red/cyan.")
        self._stereo_mode.currentIndexChanged.connect(
            lambda _: self._emit("viewport/stereoMode", self._stereo_mode.currentData()))
        stereo_row = QHBoxLayout()
        stereo_row.setSpacing(8)
        stereo_row.addWidget(self._stereo_mode)
        calibrate = QPushButton("Calibrate Anaglyph Colors…")
        calibrate.setToolTip("Match Grayscale Anaglyph's red and cyan to your glasses.")
        calibrate.clicked.connect(self._open_anaglyph_calibration)
        stereo_row.addWidget(calibrate)
        stereo_row.addStretch(1)
        vp_form.addRow("Stereo mode:", stereo_row)

        current_ipd = s.value("viewport/viewerIPD", _DEFAULTS["viewport/viewerIPD"], type=float)
        self._viewer_ipd = QDoubleSpinBox()
        self._viewer_ipd.setRange(40.0, 100.0)
        self._viewer_ipd.setSuffix(" mm")
        self._viewer_ipd.setDecimals(1)
        self._viewer_ipd.setValue(current_ipd)
        self._viewer_ipd.setToolTip("Distance between the centers of your pupils.")
        self._viewer_ipd.valueChanged.connect(lambda v: self._emit("viewport/viewerIPD", v))
        vp_form.addRow("Eye separation (IPD):", self._viewer_ipd)

        current_sdist = s.value("viewport/viewerScreenDist", _DEFAULTS["viewport/viewerScreenDist"], type=float)
        self._viewer_screen_dist = QDoubleSpinBox()
        self._viewer_screen_dist.setRange(300.0, 1500.0)
        self._viewer_screen_dist.setSuffix(" mm")
        self._viewer_screen_dist.setDecimals(0)
        self._viewer_screen_dist.setValue(current_sdist)
        self._viewer_screen_dist.setToolTip("Distance from your eyes to the screen.")
        self._viewer_screen_dist.valueChanged.connect(lambda v: self._emit("viewport/viewerScreenDist", v))
        vp_form.addRow("Screen distance:", self._viewer_screen_dist)

        scale_row = QHBoxLayout()
        scale_row.setSpacing(8)
        current_scale = s.value("viewport/stereoDepthScale", _DEFAULTS["viewport/stereoDepthScale"], type=float)
        self._stereo_scale = QSlider(Qt.Orientation.Horizontal)
        self._stereo_scale.setRange(25, 150)
        self._stereo_scale.setTickInterval(25)
        self._stereo_scale.setValue(int(round(current_scale * 100)))
        self._stereo_scale_label = QLabel(f"{int(round(current_scale * 100))}%")
        self._stereo_scale_label.setMinimumWidth(40)
        self._stereo_scale.valueChanged.connect(
            lambda v: self._stereo_scale_label.setText(f"{v}%")
        )
        self._stereo_scale.valueChanged.connect(
            lambda v: self._emit("viewport/stereoDepthScale", v / 100.0)
        )
        # A form row on macOS stays at its size hint, which left these short.
        self._stereo_scale.setMinimumWidth(2 * self._stereo_scale.sizeHint().width())
        scale_row.addWidget(self._stereo_scale)
        scale_row.addWidget(self._stereo_scale_label)
        vp_form.addRow("Stereo depth scale:", scale_row)


        current_theme = s.value("viewport/colorTheme", _DEFAULTS["viewport/colorTheme"])
        self._color_theme = QComboBox()
        self._reload_theme_items(current_theme)
        self._color_theme.currentTextChanged.connect(self._on_theme_combo_changed)
        vp_form.addRow("Color theme:", self._color_theme)

        # difference() cut faces: the tool's colour (OpenSCAD's rule) or the
        # cut object's. A viewer option rather than a language one: it is
        # honest for every existing script, and a cross-section of a
        # multi-colour model is the case it exists for (#412).
        self._keep_minuend_color = QCheckBox("Faces cut by difference() keep the color of the object they were cut from")
        self._keep_minuend_color.setChecked(
            s.value("viewport/keepMinuendColor", _DEFAULTS["viewport/keepMinuendColor"], type=bool))
        self._keep_minuend_color.setToolTip(
            "Off (the default) paints a cut face with the cutting object's color, or green\n"
            "when it has none, as OpenSCAD does. On re-renders the current design.")
        self._keep_minuend_color.toggled.connect(lambda v: self._emit("viewport/keepMinuendColor", bool(v)))
        vp_form.addRow("Cut faces:", self._keep_minuend_color)

        self._orientation_indicator = QComboBox()
        for label, value in (("Orientation cube and reference axes", "both"),
                             ("Orientation cube", "cube"),
                             ("Reference axes, as in OpenSCAD", "axes")):
            self._orientation_indicator.addItem(label, value)
        self._orientation_indicator.setCurrentIndex(max(0, self._orientation_indicator.findData(
            s.value("viewport/orientationIndicator", _DEFAULTS["viewport/orientationIndicator"]))))
        self._orientation_indicator.setToolTip(
            "The cube sits in the top-right corner, and clicking a face looks from that side.\n"
            "The reference axes sit in the lower-left corner, as OpenSCAD draws them.")
        self._orientation_indicator.currentIndexChanged.connect(
            lambda _: self._emit("viewport/orientationIndicator", self._orientation_indicator.currentData()))
        vp_form.addRow("Orientation:", self._orientation_indicator)

        tabs.addTab(viewport_tab, "Viewport")

        # --- Render tab (#554) ---
        render_tab = QWidget()
        render_form = QFormLayout(render_tab)
        self._render_on_open = QCheckBox("Render a file when it is opened")
        self._render_on_open.setChecked(
            s.value("render/onOpen", _DEFAULTS["render/onOpen"], type=bool))
        self._render_on_open.setToolTip(
            "Off opens a file without rendering it, so a file that hangs the\n"
            "renderer can still be opened and fixed. Render with F6.")
        self._render_on_open.toggled.connect(lambda v: self._emit("render/onOpen", bool(v)))
        render_form.addRow("Opening:", self._render_on_open)
        self._stop_after = QSpinBox()
        self._stop_after.setRange(0, 1_000_000)
        self._stop_after.setSpecialValueText("Never")      # shown for 0
        self._stop_after.setSuffix(" warnings")
        self._stop_after.setValue(
            s.value("render/stopAfterWarnings", _DEFAULTS["render/stopAfterWarnings"], type=int))
        self._stop_after.setToolTip(
            "Stop a render once it has produced this many warnings; nothing is\n"
            "drawn for a render stopped this way. Never renders past every warning.")
        self._stop_after.valueChanged.connect(
            lambda v: self._emit("render/stopAfterWarnings", int(v)))
        render_form.addRow("Stop rendering after:", self._stop_after)
        tabs.addTab(render_tab, "Render")

        # No Export tab: format options are asked by the export flow itself
        # (window/export_options.py), once the file name and format are
        # known. These keys live on as the defaults that dialog opens on,
        # and each export writes its answers back.
        tabs.tabBar().moveTab(1, 0)  # Viewport first
        tabs.setCurrentIndex(0)     # ...and selected by default

        # --- AI tab ---
        ai_tab = QWidget()
        ai_form = QFormLayout(ai_tab)
        ai_form.setSpacing(8)

        # One dropdown of known services rather than a bare URL field. The
        # fields below reflect whichever is selected and are stored per
        # preset, so switching services doesn't clobber the other's model
        # or key.
        self._ai_preset = QComboBox()
        for preset in PRESETS:
            self._ai_preset.addItem(preset.label, preset.id)
        current = s.value("ai/activeProvider", _DEFAULTS["ai/activeProvider"])
        idx = self._ai_preset.findData(current)
        self._ai_preset.setCurrentIndex(idx if idx >= 0 else 0)
        ai_form.addRow("Service:", self._ai_preset)

        # What to do, for whichever service is picked (#678): where a key
        # comes from, that it is billed apart from a chat subscription, and
        # the order to fill the fields in.
        self._ai_steps = QLabel()
        self._ai_steps.setWordWrap(True)
        self._ai_steps.setTextFormat(Qt.TextFormat.RichText)
        self._ai_steps.setOpenExternalLinks(True)
        self._ai_steps.setTextInteractionFlags(Qt.TextInteractionFlag.TextBrowserInteraction)
        self._ai_steps.setMinimumWidth(420)
        ai_form.addRow("", self._ai_steps)

        self._ai_base_url = QLineEdit()
        self._ai_base_url.setMinimumWidth(220)
        self._ai_base_url.editingFinished.connect(self._save_ai_base_url)
        ai_form.addRow("Base URL:", self._ai_base_url)

        # Editable: "Fetch" fills it from the server's /models endpoint when
        # one is available, but the field stays free-text because not every
        # OpenAI-protocol server implements that (and Anthropic isn't one).
        model_row = QHBoxLayout()
        model_row.setSpacing(6)
        self._ai_model = QComboBox()
        self._ai_model.setEditable(True)
        self._ai_model.setMinimumWidth(220)
        self._ai_model.currentTextChanged.connect(self._save_ai_model)
        model_row.addWidget(self._ai_model, 1)
        self._ai_fetch_models = QPushButton("Fetch")
        self._ai_fetch_models.setToolTip(
            "List the models this server offers (OpenAI-protocol only).")
        self._ai_fetch_models.clicked.connect(self._fetch_ai_models)
        model_row.addWidget(self._ai_fetch_models)
        ai_form.addRow("Model:", model_row)

        self._ai_key = QLineEdit()
        self._ai_key.setMinimumWidth(220)
        self._ai_key.setEchoMode(QLineEdit.EchoMode.Password)
        self._ai_key.editingFinished.connect(self._save_ai_key)
        ai_form.addRow("API key:", self._ai_key)

        test_row = QHBoxLayout()
        test_row.setSpacing(8)
        self._ai_test = QPushButton("Test")
        self._ai_test.setToolTip("Send one tiny request with these settings and say how it went.")
        self._ai_test.clicked.connect(self._test_ai_connection)
        test_row.addWidget(self._ai_test)
        self._ai_test_result = QLabel()
        self._ai_test_result.setWordWrap(True)
        self._ai_test_result.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        test_row.addWidget(self._ai_test_result, 1)
        ai_form.addRow("", test_row)

        # Shown only for the services that can run through a CLI (Claude,
        # Copilot). One row, relabelled and re-keyed per service, so the two
        # paths are stored separately but never both on screen. Wrapped in a
        # container so setRowVisible hides the label with it -- hiding the
        # inner widgets alone would leave the label captioning a gap.
        self._ai_cli_label = QLabel("Claude CLI:")
        self._ai_cli_row = QWidget()
        cli_row = QHBoxLayout(self._ai_cli_row)
        cli_row.setContentsMargins(0, 0, 0, 0)
        cli_row.setSpacing(6)
        self._ai_cli_path = QLineEdit()
        self._ai_cli_path.setMinimumWidth(220)
        self._ai_cli_path.editingFinished.connect(self._save_ai_cli_path)
        cli_row.addWidget(self._ai_cli_path, 1)
        browse = QPushButton("Choose…")
        browse.clicked.connect(self._browse_ai_cli_path)
        cli_row.addWidget(browse)
        ai_form.addRow(self._ai_cli_label, self._ai_cli_row)

        self._ai_cli_status = QLabel()
        self._ai_cli_status.setWordWrap(True)
        ai_form.addRow("", self._ai_cli_status)
        self._ai_form = ai_form

        self._ai_note = QLabel()
        self._ai_note.setWordWrap(True)
        self._ai_note.setEnabled(False)
        ai_form.addRow("", self._ai_note)

        self._ai_preset.currentIndexChanged.connect(self._on_ai_preset_changed)
        self._load_ai_preset_fields()

        # Other AI apps (#1231): not per service, so below the service's
        # fields. Off by default -- it opens a localhost port.
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        ai_form.addRow(sep)
        self._ext_mcp = QCheckBox("Let other AI apps use BelfrySCAD's tools (MCP)")
        self._ext_mcp.setChecked(s.value(ai_external.ENABLED_KEY, False, type=bool))
        self._ext_mcp.toggled.connect(self._save_ext_mcp)
        ai_form.addRow("Other AI apps:", self._ext_mcp)
        self._ext_port = QSpinBox()
        self._ext_port.setRange(1024, 65535)
        self._ext_port.setValue(s.value(ai_external.PORT_KEY,
                                        ai_external.DEFAULT_PORT, type=int))
        self._ext_port.editingFinished.connect(self._save_ext_mcp)
        ai_form.addRow("Port:", self._ext_port)
        cmd_row = QHBoxLayout()
        cmd_row.setSpacing(6)
        self._ext_cmd = QLineEdit()
        self._ext_cmd.setReadOnly(True)
        self._ext_cmd.setMinimumWidth(220)
        cmd_row.addWidget(self._ext_cmd, 1)
        copy = QPushButton("Copy")
        copy.clicked.connect(
            lambda: QApplication.clipboard().setText(self._ext_cmd.text()))
        cmd_row.addWidget(copy)
        ai_form.addRow("Claude Code:", cmd_row)
        ext_note = QLabel(
            "Run that command once in a terminal to add BelfrySCAD to Claude "
            "Code; other MCP clients take the same URL and header. They see "
            "your open scripts as the chat does, and their edits come to the "
            "chat pane for review. The command holds a secret token: don't "
            "share it.")
        ext_note.setWordWrap(True)
        ext_note.setEnabled(False)
        ai_form.addRow("", ext_note)
        self._show_ext_mcp()

        # Traffic log (#1225): for bug reports, so a problem report can carry
        # what was actually sent and received.
        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        ai_form.addRow(sep)
        log_on = QCheckBox("Log AI traffic to a file (for bug reports)")
        log_on.setChecked(s.value(ai_log.ENABLED_KEY, False, type=bool))
        log_on.toggled.connect(lambda on: s.setValue(ai_log.ENABLED_KEY, on))
        ai_form.addRow("Traffic log:", log_on)
        log_row = QHBoxLayout()
        log_row.setSpacing(6)
        log_path = QLineEdit(ai_log.path())
        log_path.setReadOnly(True)
        log_row.addWidget(log_path, 1)
        show = QPushButton("Show File")
        show.clicked.connect(self._show_ai_log)
        log_row.addWidget(show)
        ai_form.addRow("File:", log_row)
        log_note = QLabel(
            "Turn this on, repeat what went wrong, then attach the file to "
            "your bug report. It holds your messages and the scripts the AI "
            "read, but never API keys. Turn it off when you are done.")
        log_note.setWordWrap(True)
        log_note.setEnabled(False)
        ai_form.addRow("", log_note)

        # The per-service instructions run long enough to push the fields
        # past the dialog's bottom edge, so the tab scrolls vertically.
        ai_scroll = QScrollArea()
        ai_scroll.setWidget(ai_tab)
        ai_scroll.setWidgetResizable(True)
        ai_scroll.setFrameShape(QFrame.Shape.NoFrame)
        ai_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        tabs.addTab(ai_scroll, "AI")

        # --- Keyboard tab (#821): the commands of the window it was opened from ---
        bindings = getattr(parent, "_shortcut_bindings", None)
        if bindings is not None:
            from belfryscad.window.keyboard_pane import KeyboardPane
            tabs.addTab(KeyboardPane(bindings, self), "Keyboard")

        # --- Close button ---
        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.close)
        outer.addWidget(buttons)

    def _emit(self, key, value):
        save_preferences({key: value})
        if self._on_change:
            self._on_change()

    def _open_anaglyph_calibration(self):
        from belfryscad.window.anaglyph_calibration import AnaglyphCalibrationDialog
        dlg = getattr(self, "_anaglyph_dialog", None)
        if dlg is None:
            dlg = self._anaglyph_dialog = AnaglyphCalibrationDialog(self, self._emit)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    # -- AI tab -------------------------------------------------------------

    def _cli_service(self):
        """(label, settings key, PATH lookup, display name) for the selected
        service, or None when it has no CLI."""
        return _CLI_SERVICES.get(self._current_ai_preset().id)

    def _cli_key(self) -> str:
        svc = self._cli_service()
        return svc[1] if svc else CLI_PATH_KEY

    def _save_ai_cli_path(self):
        path = self._ai_cli_path.text().strip()
        app_settings().setValue(self._cli_key(), path)
        self._update_ai_cli_status()

    def _browse_ai_cli_path(self):
        svc = self._cli_service()
        name = svc[3] if svc else "CLI"
        found = svc[2]() if svc else None
        start = self._ai_cli_path.text().strip() or found or str(Path.home())
        path, _ = QFileDialog.getOpenFileName(self, f"Choose the {name}", start)
        if not path:
            return
        self._ai_cli_path.setText(path)
        self._save_ai_cli_path()

    def _update_ai_cli_status(self):
        """Say which binary will actually be used, and why."""
        svc = self._cli_service()
        if svc is None:
            return
        name, found = svc[3], svc[2]()
        configured = self._ai_cli_path.text().strip()
        if configured:
            if not Path(configured).is_file():
                self._ai_cli_status.setText("⚠ No file at that path — falling back to PATH.")
            elif not os.access(configured, os.X_OK):
                self._ai_cli_status.setText("⚠ That file is not executable — falling back to PATH.")
            else:
                self._ai_cli_status.setText(f"Using {configured}")
                self._ai_cli_status.setEnabled(True)
                return
            self._ai_cli_status.setEnabled(True)
            return
        if found:
            self._ai_cli_status.setText(f"Using {found} (from PATH)")
        else:
            self._ai_cli_status.setText(
                f"No {name} on PATH. Choose one to use this service.")
        self._ai_cli_status.setEnabled(bool(found))

    #
    # Everything is stored per preset (model, base URL, and the API key --
    # which lives in the OS keychain under the preset id, so keys for
    # different services coexist and swapping services keeps both).

    def _current_ai_preset(self):
        return preset_for(self._ai_preset.currentData())

    def _load_ai_preset_fields(self):
        """Repopulate the fields from whichever preset is selected. Guarded
        against re-entrancy: setting the widgets fires their own change
        signals, which would otherwise write one preset's values under
        another's keys."""
        self._loading_ai = True
        try:
            p = self._current_ai_preset()
            s = app_settings()
            self._ai_base_url.setText(s.value(base_url_key(p.id), p.base_url))
            self._ai_base_url.setPlaceholderText(p.base_url or "https://…/v1")

            self._ai_model.clear()
            self._ai_model.setEditText(s.value(model_key(p.id), ""))
            self._ai_model.lineEdit().setPlaceholderText(p.model_hint)

            self._ai_key.setText(get_api_key(p.id) or "")
            self._ai_key.setPlaceholderText(
                "" if p.needs_key
                else "only for the API-key route" if p.protocol == "anthropic"
                else "(not needed for this service)")
            # Hidden, not just empty, where a key can never be used -- a
            # local Ollama has no auth, so the field is dead space.
            self._ai_form.setRowVisible(self._ai_key, p.accepts_key)

            anthropic = p.protocol == "anthropic"
            # Copilot has no endpoint of its own to point at: the CLI talks
            # to GitHub on its own credentials, so a base URL would be
            # ignored and Fetch has nothing to ask.
            no_endpoint = anthropic or p.id == "copilot"
            self._ai_base_url.setEnabled(not no_endpoint)
            # Anthropic lists its models too (with a key); only Copilot has
            # nothing to ask.
            self._ai_fetch_models.setEnabled(p.id != "copilot")
            self._ai_steps.setText(SETUP_STEPS.get(p.id, "") +
                                   f"<p>Step-by-step guide: <a href='{WIKI_URL}'>AI Chat on the wiki</a></p>")
            self._ai_test_result.setText("")
            svc = _CLI_SERVICES.get(p.id)
            self._ai_form.setRowVisible(self._ai_cli_row, svc is not None)
            self._ai_form.setRowVisible(self._ai_cli_status, svc is not None)
            if svc is not None:
                self._ai_cli_label.setText(svc[0])
                self._ai_cli_path.setText(s.value(svc[1], ""))
                self._ai_cli_path.setPlaceholderText(
                    "Found on PATH" if svc[2]() else "Not found on PATH — set it here")
                self._update_ai_cli_status()
            # Claude's line answers "is this set up?", so not greyed out.
            self._ai_note.setEnabled(anthropic)
            if anthropic:
                self._ai_note.setText(self._claude_route()[1])
            elif p.id == "copilot":
                self._ai_note.setText(
                    "Runs through the `copilot` CLI, which uses your GitHub "
                    "login — no API key. Install with "
                    "`npm install -g @github/copilot`, then `copilot login`.")
            elif not p.needs_key:
                self._ai_note.setText("Local server — an API key is usually not needed.")
            else:
                self._ai_note.setText("")
        finally:
            self._loading_ai = False

    def _show_ai_log(self):
        """Open the log's folder in Finder/Explorer (made first, so there is
        always somewhere to open)."""
        import os
        folder = os.path.dirname(ai_log.path())
        os.makedirs(folder, exist_ok=True)
        QDesktopServices.openUrl(QUrl.fromLocalFile(folder))

    def _show_ext_mcp(self):
        on = self._ext_mcp.isChecked()
        self._ext_port.setEnabled(on)
        self._ext_cmd.setText(ai_external.claude_command(
            self._ext_port.value(), ai_external.token()) if on else "")

    def _save_ext_mcp(self, *_):
        save_preferences({ai_external.PORT_KEY: self._ext_port.value()})
        self._emit(ai_external.ENABLED_KEY, self._ext_mcp.isChecked())
        self._show_ext_mcp()

    def _on_ai_preset_changed(self):
        self._emit("ai/activeProvider", self._ai_preset.currentData())
        self._load_ai_preset_fields()

    def _save_ai_base_url(self):
        if not getattr(self, "_loading_ai", False):
            self._emit(base_url_key(self._current_ai_preset().id),
                       self._ai_base_url.text().strip())

    def _current_model_id(self) -> str:
        """The model id, never the decorated label. List entries display a
        "(vision)" marker but keep the real id in item data; anything the
        user typed themselves is taken verbatim."""
        i = self._ai_model.currentIndex()
        if i >= 0 and self._ai_model.itemText(i) == self._ai_model.currentText():
            data = self._ai_model.itemData(i)
            if data:
                return str(data)
        return self._ai_model.currentText().strip()

    def _save_ai_model(self):
        if not getattr(self, "_loading_ai", False):
            self._emit(model_key(self._current_ai_preset().id),
                       self._current_model_id())

    def _save_ai_key(self):
        # API keys go through the OS keychain (ai_secrets), not
        # save_preferences/QSettings -- the one exception to every other
        # control here saving through _emit.
        if getattr(self, "_loading_ai", False):
            return
        preset_id = self._current_ai_preset().id
        key = self._ai_key.text().strip()
        if key:
            set_api_key(preset_id, key)
        else:
            delete_api_key(preset_id)
        if self._current_ai_preset().protocol == "anthropic":
            self._ai_note.setText(self._claude_route()[1])
        if self._on_change:
            self._on_change()

    def _claude_route(self) -> tuple[str, str]:
        """How the chat would reach Claude right now, as (route, sentence)."""
        from belfryscad.window.ai_cli import find_claude_cli
        return claude_route(os.environ.get("ANTHROPIC_API_KEY", "").strip(),
                            find_claude_cli(), self._ai_key.text().strip())

    def _test_ai_connection(self):
        """Run the test off the GUI thread -- a CLI or a slow server can take
        many seconds -- and report it when done."""
        import threading
        from belfryscad.window.ai_copilot_cli import find_copilot_cli
        p = self._current_ai_preset()
        base = self._ai_base_url.text().strip() or p.base_url
        model = self._current_model_id()
        key = self._ai_key.text().strip()
        cli = None
        if p.protocol == "anthropic":
            route = self._claude_route()[0]
            if route == "http-env":
                key = os.environ.get("ANTHROPIC_API_KEY", "").strip()
            elif route == "cli":
                from belfryscad.window.ai_cli import find_claude_cli
                key, cli = "", find_claude_cli()
        copilot = find_copilot_cli() if p.id == "copilot" else None
        self._ai_test.setEnabled(False)
        self._ai_test_result.setText("Testing…")
        result = {}
        worker = threading.Thread(
            target=lambda: result.update(r=check_connection(p, base, model, key, cli, copilot)),
            daemon=True)
        worker.start()

        def poll():
            if worker.is_alive():
                QTimer.singleShot(150, poll)
                return
            ok, message = result.get("r", (False, "The test did not finish."))
            self._ai_test.setEnabled(True)
            self._ai_test_result.setStyleSheet("" if ok else "color: #c0392b;")
            self._ai_test_result.setText(message)
        QTimer.singleShot(150, poll)

    def _fetch_ai_models(self):
        p = self._current_ai_preset()
        base = self._ai_base_url.text().strip() or p.base_url
        if not base:
            self._ai_note.setText("Set a Base URL first.")
            return
        keep = self._current_model_id()
        key = self._ai_key.text().strip() or get_api_key(p.id) or ""
        if p.protocol == "anthropic":
            key = os.environ.get("ANTHROPIC_API_KEY", "").strip() or key
            if not key:
                self._ai_note.setText(
                    "Listing Claude's models needs an API key. With the Claude CLI instead, "
                    "leave Model empty to use its default, or type a model name.")
                return
        elif p.needs_key and not key:
            self._ai_note.setText("Enter the API key first; listing models needs it.")
            return
        self._ai_note.setText("Fetching models…")
        QApplication.processEvents()
        try:
            models = (list_anthropic_models(base, key) if p.protocol == "anthropic"
                      else list_models(base, key))
        except Exception as e:      # noqa: BLE001 -- reported, not raised
            self._ai_note.setText(f"Couldn't list models: {friendly_error(e, p.label)}")
            return
        if not models:
            self._ai_note.setText("Server returned no models.")
            return

        # Where capabilities are known (Ollama reports them; the
        # OpenAI-protocol /models endpoint doesn't), hide models without
        # tool support entirely -- the pane always sends tools, so those
        # fail the whole request rather than merely working less well.
        caps = list_model_capabilities(base)
        hidden = 0
        if caps:
            usable = [m for m in models if "tools" in caps.get(m, set())]
            hidden = len(models) - len(usable)
            models = usable
        if not models:
            self._ai_note.setText(
                f"None of this server's {hidden} models support tool calling.")
            return

        self._loading_ai = True
        try:
            self._ai_model.clear()
            for m in models:
                # Display may carry a "(vision)" marker, so the real id is
                # kept in item data -- see _current_model_id.
                label = m + ("  (vision)" if "vision" in caps.get(m, set()) else "")
                self._ai_model.addItem(label, m)
            self._ai_model.setEditText(keep or models[0])
        finally:
            self._loading_ai = False
        self._save_ai_model()
        note = f"{len(models)} usable models."
        if hidden:
            note += f"  ({hidden} hidden: no tool support.)"
        if caps:
            note += "  “(vision)” models can also use view_viewport."
        self._ai_note.setText(note)

    _MANAGE_THEMES = "Manage Color Themes..."  # trailing combo entry, after a separator

    def _reload_theme_items(self, select: str = None):
        """(Re)populate the color-theme combo from `all_themes()`, plus a
        trailing separator + "Manage..." entry -- called at init and again
        after the Manager dialog closes, in case a custom theme was
        added/renamed/deleted while it was open."""
        select = select or self._color_theme.currentText() or load_preference("viewport/colorTheme")
        if select == self._MANAGE_THEMES:
            # Reached when re-populating right after the user picked
            # "Manage..." itself (see _on_theme_combo_changed) -- that's
            # not a real theme, fall back to the actually-active one.
            select = load_preference("viewport/colorTheme")
        self._color_theme.blockSignals(True)
        self._color_theme.clear()
        self._color_theme.addItems(sorted(all_themes()))
        self._color_theme.insertSeparator(self._color_theme.count())
        self._color_theme.addItem(self._MANAGE_THEMES)
        idx = self._color_theme.findText(select)
        self._color_theme.setCurrentIndex(idx if idx >= 0 else 0)
        self._color_theme.blockSignals(False)

    def _on_theme_combo_changed(self, v: str):
        if v == self._MANAGE_THEMES:
            self._open_theme_manager()
            return
        self._emit("viewport/colorTheme", v)

    def _open_theme_manager(self):
        # Reuse the same instance across repeated "Manage..." selections
        # (same singleton-window convention as MainWindow._open_library_
        # manager) rather than opening a new one every time -- needed now
        # that this is non-modal, so nothing stops the user picking
        # "Manage..." again while one is already open.
        if not hasattr(self, '_theme_manager_dialog') or self._theme_manager_dialog is None:
            self._theme_manager_dialog = ColorThemeManagerDialog(
                parent=self, on_close=self._on_theme_manager_closed,
                on_selection_changed=self._sync_active_theme,
            )
            self._theme_manager_dialog.destroyed.connect(
                lambda: setattr(self, '_theme_manager_dialog', None)
            )
        self._theme_manager_dialog.show()
        self._theme_manager_dialog.raise_()
        self._theme_manager_dialog.activateWindow()

    def _sync_active_theme(self, select: str = None):
        """Reflect `select` (or, if `None`, whatever's already showing) in
        the Color theme dropdown and re-apply preferences -- shared by
        every path that needs the dropdown/live app theme to track the
        Manager: live, on each list selection change there
        (`on_selection_changed`), and again defensively when the Manager
        closes (`_on_theme_manager_closed`), in case the active theme
        was edited, renamed, or deleted without a matching selection
        change (e.g. Delete auto-selects a different row, which already
        goes through the live path too, but this catches anything else)."""
        self._reload_theme_items(select=select)
        self._emit("viewport/colorTheme", self._color_theme.currentText())

    def _on_theme_manager_closed(self):
        self._sync_active_theme()


class _ColorSwatchButton(QWidget):
    """A clickable color swatch (a thin-black-outlined rectangle) followed
    by its "#RRGGBB" hex text -- clicking either opens `QColorDialog` to
    pick a new color. Colors are RGBA float tuples (0-1 range, alpha
    always 1.0), matching this app's existing color convention
    (`color_themes.py`) rather than `QColor`."""

    colorChanged = Signal()

    def __init__(self, color: tuple, parent=None):
        super().__init__(parent)
        self._color = tuple(color[:3]) + (1.0,)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(6)
        self._swatch = QLabel()
        self._swatch.setFixedSize(28, 18)
        self._hex_label = QLabel()
        layout.addWidget(self._swatch)
        layout.addWidget(self._hex_label)
        layout.addStretch(1)
        self._refresh()

    def _refresh(self):
        qc = self._qcolor()
        self._swatch.setStyleSheet(f"background-color: {qc.name()}; border: 1px solid black;")
        self._hex_label.setText(qc.name().upper())

    def _qcolor(self) -> QColor:
        r, g, b, _a = self._color
        return QColor.fromRgbF(r, g, b)

    def color(self) -> tuple:
        return self._color

    def setColor(self, color: tuple):
        self._color = tuple(color[:3]) + (1.0,)
        self._refresh()

    def mousePressEvent(self, event):
        if event.button() == Qt.MouseButton.LeftButton:
            chosen = QColorDialog.getColor(self._qcolor(), self, "Choose Color")
            if chosen.isValid():
                self._color = (chosen.redF(), chosen.greenF(), chosen.blueF(), 1.0)
                self._refresh()
                self.colorChanged.emit()
        super().mousePressEvent(event)


class ColorThemeEditorDialog(QDialog):
    """Name + 4 color-swatch rows (Background/Object/Axes/Vertex -- the
    last one labeled just "Vertex" in the UI even though the underlying
    data key is `unselected_vertex`). Used for New/Copy/Edit alike in
    `ColorThemeManagerDialog`; the caller passes the starting name/colors
    and reads them back via `result_name()`/`result_colors()` after
    `exec()` returns Accepted."""

    _LABELS = [("background", "Background:"), ("object", "Object:"),
               ("axes", "Axes:"), ("unselected_vertex", "Vertex:")]

    def __init__(self, name: str, colors: dict, existing_names: set, parent=None):
        super().__init__(parent)
        self.setWindowTitle("Color Theme")
        self.setModal(True)
        self._existing_names = existing_names  # every OTHER theme's name (collision check)

        layout = QVBoxLayout(self)
        layout.setSpacing(12)

        form = QFormLayout()
        form.setSpacing(8)
        self._name_edit = QLineEdit(name)
        form.addRow("Name:", self._name_edit)

        self._swatches: dict[str, _ColorSwatchButton] = {}
        for key, label in self._LABELS:
            swatch = _ColorSwatchButton(colors[key])
            self._swatches[key] = swatch
            form.addRow(label, swatch)
        layout.addLayout(form)

        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save | QDialogButtonBox.StandardButton.Cancel
        )
        buttons.button(QDialogButtonBox.StandardButton.Save).clicked.connect(self._on_save)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    def _on_save(self):
        name = self._name_edit.text().strip()
        if not name:
            QMessageBox.warning(self, "Color Theme", "Name can't be empty.")
            return
        if name in self._existing_names:
            QMessageBox.warning(self, "Color Theme", f'"{name}" is already in use.')
            return
        self.accept()

    def result_name(self) -> str:
        return self._name_edit.text().strip()

    def result_colors(self) -> dict:
        return {key: self._swatches[key].color() for key, _ in self._LABELS}


class _ColorThemePreview(Viewport):
    """A real, live `Viewport` showing a simple octahedron (reusing
    `_diamond_faces`'s existing octahedron geometry -- same shape already
    used for `_PathViewport`'s "same_angle" bezier marker) with dodecahedron
    vertex markers at its 6 corners, so `ColorThemeManagerDialog`'s list
    selection can be previewed in the actual rendering pipeline rather than
    a static swatch mockup.

    The octahedron mesh is uploaded once with `color=None`, which already
    tracks the live theme's object color fresh every draw (`renderer.
    _default_color`) -- no re-upload needed when the theme changes, same
    as any other data-viewer mesh. Vertex markers bake their color directly
    into the uploaded triangle data (same as every other marker in this
    app), so those alone are rebuilt in `apply_theme`."""

    _RADIUS = 1.0
    _MARKER_RADIUS = 0.08

    def __init__(self, parent=None):
        super().__init__(parent, selectable=False)
        self.setMinimumSize(200, 200)
        # Off by default on SceneRenderer -- without it, markers on the far
        # side of the octahedron draw right through the solid mesh instead
        # of being occluded by it (same fix GridViewer/VNFViewer apply).
        self._renderer.depth_test_points = True
        # apply_theme() is typically called (via ColorThemeManagerDialog's
        # _update_preview) before GL has ever initialized -- the dialog
        # populates its list, which selects a row and previews it, all
        # synchronously in __init__, well before the widget is first shown/
        # painted. schedule_load only remembers ONE pending callback, so
        # apply_theme must NOT call schedule_load itself (that would
        # clobber the _load_mesh callback registered below and the mesh
        # would never get uploaded) -- it just records the latest requested
        # colors, and _load_mesh applies them once GL is actually ready.
        self._pending_colors = COLOR_THEMES[DEFAULT_COLOR_THEME]
        self.schedule_load(self._load_mesh)

    def _load_mesh(self):
        tris = _diamond_faces(self._RADIUS, False)
        positions, normals = [], []
        for v0, v1, v2 in tris:
            n = np.cross(v1 - v0, v2 - v0)
            ln = np.linalg.norm(n)
            if ln > 0:
                n = n / ln
            positions.extend([v0, v1, v2])
            normals.extend([n, n, n])
        self._renderer.upload_mesh(
            np.array(positions, dtype=np.float32), np.array(normals, dtype=np.float32)
        )
        bb = np.array([self._RADIUS] * 3, dtype=np.float32)
        self.frame_scene(-bb, bb)
        self._apply_colors_now(self._pending_colors)

    def apply_theme(self, colors: dict):
        self._pending_colors = colors
        if self._ctx is not None:
            # This path runs from _update_preview -- a plain QListWidget.
            # currentItemChanged handler, not this widget's own paintGL
            # cycle -- so the GL calls in _apply_colors_now/_rebuild_markers
            # need an explicit makeCurrent()/doneCurrent() bracket here, or
            # they'd mutate whatever OTHER GL widget's context happened to
            # be bound at the time (typically the main window's viewport),
            # corrupting its state (same class of bug the data viewers' own
            # GL-mutating methods guard against).
            #
            # _load_mesh's call to the same methods below must NOT be
            # bracketed the same way -- it runs inside initializeGL(),
            # where Qt has already made this widget's context current and
            # keeps relying on that after initializeGL() returns; an extra
            # doneCurrent() there tears down state Qt's own QOpenGLWidget
            # internals still needed. This was a real, previously-shipped
            # bug (not just theoretical): it corrupted native Qt/window
            # bookkeeping in a way that didn't crash immediately, only
            # surfacing later as a SIGBUS alignment fault deep inside Qt's
            # own key-event handling on an unrelated subsequent keypress --
            # confusing to diagnose from that crash alone, since nothing
            # in the traceback pointed back to this dialog.
            self.makeCurrent()
            self._apply_colors_now(colors)
            self.doneCurrent()
        self.update()

    def _apply_colors_now(self, colors: dict):
        self._renderer.bg_color = colors["background"]
        self._renderer._default_color = colors["object"]
        self._renderer.axes_color = colors["axes"]
        self._renderer.unselected_vertex_color = colors["unselected_vertex"]
        self._rebuild_markers(colors["unselected_vertex"])

    def _rebuild_markers(self, color: tuple):
        self._renderer.clear_points()
        unit_faces = _dodecahedron_faces(1.0, False)
        marker_color = np.array(color[:3], dtype=np.float32)
        marker_tris = []
        for pt in (np.array(v, dtype=np.float32) for v in (
            (self._RADIUS, 0, 0), (-self._RADIUS, 0, 0),
            (0, self._RADIUS, 0), (0, -self._RADIUS, 0),
            (0, 0, self._RADIUS), (0, 0, -self._RADIUS),
        )):
            marker_tris.extend(_lit_marker_triangles(pt, self._MARKER_RADIUS, unit_faces, marker_color))
        if marker_tris:
            self._renderer.upload_points(np.array(marker_tris, dtype=np.float32))


class ColorThemeManagerDialog(QDialog):
    """List every theme (built-in + custom), with New/Copy/Edit/Delete/
    Import/Export buttons -- same list-plus-button-row shape as
    `LibraryManagerWindow` (`library_manager.py`), not a new UI pattern.
    Built-in themes are shown (so they're browsable/exportable/copyable)
    but not editable or deletable -- `_DEFAULTS`-derived data, not user
    data.

    Non-modal (`.show()`, not `.exec()`), same reasoning as
    `PreferencesDialog` -- this dialog embeds a real `Viewport` (`_vp`,
    the live preview) whose own Cmd+0-9 etc. shortcuts need to keep
    working, which a Qt-modal dialog would suppress. `on_close` (called
    from `closeEvent`, since there's no `dialog.exec()` return to hang
    post-close logic off of anymore) lets the opener react when the user
    closes this dialog -- `PreferencesDialog._open_theme_manager` uses
    it to refresh the Color Theme dropdown and re-apply preferences.
    `on_selection_changed(name)` fires the same sync live, on every list
    selection change, not just at close -- so the Preferences dropdown
    (and, as a consequence of how it's wired, the whole app's live theme)
    tracks whatever's currently highlighted here while browsing, not just
    whatever was selected the moment the dialog happened to close."""

    def __init__(self, parent=None, on_close=None, on_selection_changed=None):
        super().__init__(parent)
        self.setWindowTitle("Manage Color Themes")
        self.setMinimumSize(700, 400)
        self.resize(760, 440)
        self._on_close = on_close
        self._on_selection_changed = on_selection_changed

        self._custom = load_custom_themes()

        outer = QVBoxLayout(self)
        outer.setSpacing(8)

        # Splitter holds ONLY the list and the preview, each a single direct
        # child widget, so both get exactly the same height -- the CRUD/
        # Close buttons live in their own full-width row below instead of
        # being stacked under the list inside a wrapper widget, which
        # previously made the list column shorter than the preview
        # (the preview, alone in its splitter half, filled the whole
        # splitter height; the list didn't, since its own button row ate
        # some of that height out of the left half only).
        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter, 1)

        self._list = QListWidget()
        self._list.currentItemChanged.connect(self._update_button_states)
        self._list.currentItemChanged.connect(self._update_preview)
        splitter.addWidget(self._list)

        # Named _vp (not e.g. _preview), matching every other viewer
        # dialog's own attribute name (VNFViewer/PathViewer/GridViewer/
        # RegionViewer/AffineMatrixViewer): MainWindow._active_viewer_
        # viewport() resolves View-menu shortcuts (Cmd+0-9 view presets
        # etc.) by checking `hasattr(QApplication.activeWindow(), '_vp')`
        # on whichever window currently has focus -- a differently-named
        # attribute would silently fall through to the main window's own
        # viewport instead, appearing as "the shortcuts don't work" while
        # this dialog is focused.
        self._vp = _ColorThemePreview()
        splitter.addWidget(self._vp)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setSizes([260, 440])

        # One row for everything below the splitter, so Close lines up
        # vertically with the CRUD buttons instead of sitting in its own
        # row underneath them.
        btn_row = QHBoxLayout()
        self._btn_new = QPushButton("New...")
        self._btn_new.clicked.connect(self._on_new)
        self._btn_copy = QPushButton("Copy...")
        self._btn_copy.clicked.connect(self._on_copy)
        self._btn_edit = QPushButton("Edit...")
        self._btn_edit.clicked.connect(self._on_edit)
        self._btn_delete = QPushButton("Delete")
        self._btn_delete.clicked.connect(self._on_delete)
        for b in (self._btn_new, self._btn_copy, self._btn_edit, self._btn_delete):
            btn_row.addWidget(b)
        btn_row.addStretch(1)
        self._btn_import = QPushButton("Import...")
        self._btn_import.clicked.connect(self._on_import)
        self._btn_export = QPushButton("Export...")
        self._btn_export.clicked.connect(self._on_export)
        btn_row.addWidget(self._btn_import)
        btn_row.addWidget(self._btn_export)

        buttons = QDialogButtonBox(QDialogButtonBox.StandardButton.Close)
        buttons.rejected.connect(self.close)
        buttons.accepted.connect(self.close)
        btn_row.addWidget(buttons)

        outer.addLayout(btn_row)

        self._reload_list()

    def _update_preview(self, *_):
        name = self._selected_name()
        colors = all_themes().get(name) if name else None
        self._vp.apply_theme(colors or COLOR_THEMES[DEFAULT_COLOR_THEME])
        if name and self._on_selection_changed:
            self._on_selection_changed(name)

    def closeEvent(self, event):
        super().closeEvent(event)
        if self._on_close:
            self._on_close()

    # -- list population --------------------------------------------------

    def _reload_list(self, select: str = None):
        self._list.blockSignals(True)
        self._list.clear()
        for name in sorted(all_themes()):
            label = f"{name} (built-in)" if is_builtin(name) else name
            item = QListWidgetItem(label)
            item.setData(Qt.ItemDataRole.UserRole, name)
            self._list.addItem(item)
            if name == select:
                self._list.setCurrentItem(item)
        self._list.blockSignals(False)
        if select is None and self._list.count() and self._list.currentRow() < 0:
            self._list.setCurrentRow(0)
        self._update_button_states()
        self._update_preview()

    def _selected_name(self) -> str:
        item = self._list.currentItem()
        return item.data(Qt.ItemDataRole.UserRole) if item else None

    def _update_button_states(self, *_):
        name = self._selected_name()
        editable = name is not None and not is_builtin(name)
        self._btn_copy.setEnabled(name is not None)
        self._btn_edit.setEnabled(editable)
        self._btn_delete.setEnabled(editable)
        self._btn_export.setEnabled(name is not None)

    # -- actions ------------------------------------------------------------

    def _save_and_reload(self, select: str):
        save_custom_themes(self._custom)
        self._reload_list(select=select)

    def _on_new(self):
        default_colors = {k: (0.5, 0.5, 0.5, 1.0) for k in THEME_COLOR_KEYS}
        name = unique_theme_name("New Theme", all_themes())
        self._open_editor(name, default_colors)

    def _on_copy(self):
        src = self._selected_name()
        if src is None:
            return
        colors = all_themes()[src]
        name = unique_theme_name(f"{src} copy", all_themes())
        self._open_editor(name, colors)

    def _on_edit(self):
        name = self._selected_name()
        if name is None or is_builtin(name):
            return
        self._open_editor(name, self._custom[name], editing=name)

    def _open_editor(self, name: str, colors: dict, editing: str = None):
        existing = set(all_themes()) - ({editing} if editing else set())
        dialog = ColorThemeEditorDialog(name, colors, existing, parent=self)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        new_name = dialog.result_name()
        new_colors = dialog.result_colors()
        if editing and editing != new_name:
            del self._custom[editing]
        self._custom[new_name] = new_colors
        self._save_and_reload(new_name)

    def _on_delete(self):
        name = self._selected_name()
        if name is None or is_builtin(name):
            return
        reply = QMessageBox.question(
            self, "Delete Color Theme", f'Delete "{name}"?',
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        del self._custom[name]
        self._save_and_reload(select=None)

    def _on_import(self):
        path, _ = QFileDialog.getOpenFileName(self, "Import Color Theme", "", "Color Theme (*.json)")
        if not path:
            return
        try:
            with open(path, "r") as f:
                data = json.load(f)
            name = str(data["name"])
            colors = {k: tuple(data[k]) for k in THEME_COLOR_KEYS}
        except (OSError, ValueError, KeyError, TypeError) as e:
            QMessageBox.warning(self, "Import Color Theme", f"Couldn't read this file:\n{e}")
            return
        name = unique_theme_name(name, all_themes())
        self._custom[name] = colors
        self._save_and_reload(select=name)

    def _on_export(self):
        name = self._selected_name()
        if name is None:
            return
        colors = all_themes()[name]
        path, _ = QFileDialog.getSaveFileName(self, "Export Color Theme", f"{name}.json", "Color Theme (*.json)")
        if not path:
            return
        data = {"name": name, **{k: list(colors[k]) for k in THEME_COLOR_KEYS}}
        with open(path, "w") as f:
            json.dump(data, f, indent=2)
