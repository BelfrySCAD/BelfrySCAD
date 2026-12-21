"""Docs pane -- formatted preview and validation of a file's openscad_docsgen
comments, with Examples and Figures rendered as real images.

The work is the same code `belfryscad --docsgen` runs (belfryscad.docsgen),
so what shows here is what a docs build would publish, and an error listed
here is an error that build would report.

It all happens on one dedicated worker thread. That is not just to keep the
UI responsive: docsgen's parser, its error log and the offscreen renderer
are process-wide singletons, so two previews running at once would tread on
each other. Requests that arrive while a build is running are coalesced --
only the newest survives, since older ones describe text the user has
already moved past.
"""
from __future__ import annotations

from PySide6.QtCore import QObject, QThread, QTimer, QUrl, Qt, Signal
from PySide6.QtGui import (QColor, QFont, QFontInfo, QImage, QPalette, QTextBlockFormat, QTextCursor, QTextDocument,
                            QTextCharFormat, QTextFormat, QTextFrameFormat, QTextTable)
from PySide6.QtWidgets import (QApplication, QFileDialog, QHBoxLayout, QLabel, QMenu, QPushButton, QToolButton,
                                QSplitter, QTextBrowser, QTreeWidget,
                                QTreeWidgetItem, QVBoxLayout, QWidget)

from belfryscad.window.web_links import open_web_link
from belfryscad.window.preferences import load_preference, save_preferences
from belfryscad.eval_stack import EVAL_STACK_BYTES

_LEVEL_ORDER = {"error": 0, "warning": 1, "notice": 2}

# The numbers below are taken from GitHub's own published markdown CSS
# (github-markdown-css, the mirror of what renders a BOSL2 wiki page), so
# this pane reads like the page the docs will actually be published to.
# Colours are expressed as a blend between the palette's text and base
# rather than GitHub's literal hex, so they track a dark theme instead of
# freezing the light one.

#: `pre { padding: 16px }`. Qt block backgrounds already span the full text
#: width, so the whole inset is left/right margin -- there is no separate
#: outer indent.
_CODE_PADDING = 16
_CODE_VERTICAL_PADDING = 12

#: `h1/h2 { padding-bottom: .3em }`, plus the space above that GitHub gets
#: from `h1 { margin: .67em 0 }`. Qt gives headings no margins of their own.
_HEADING_TOP_MARGIN = {1: 22, 2: 16}
_HEADING_RULE_GAP = 6

#: `border-bottom: 1px solid var(--borderColor-muted)` -- #d1d9e0 at 70%
#: alpha over white, about #dde2e7. That is a hairline, far lighter than
#: Qt's default (which draws the rule in the full text colour).
_RULE_FADE = 0.86

#: `--bgColor-muted: #f6f8fa` -- the shared background of code blocks and
#: striped table rows. Nine points off white, where a flat mid-grey would
#: shout.
_TINT_MIX = 0.035

#: `table th, table td { border: 1px solid var(--borderColor-default) }`
#: -- #d1d9e0, a touch stronger than the heading rule.
_TABLE_BORDER_FADE = 0.78

#: `table th, table td { padding: 6px 13px }`. Qt has one padding value per
#: table rather than per axis, so this takes the vertical figure.
_TABLE_CELL_PADDING = 6

#: A render placeholder sits in its own tinted box. Stronger than the code
#: tint so the two do not read as the same kind of thing -- one is content,
#: the other is a control. Qt has no block border (only frames and table
#: cells have one), and wrapping each placeholder in a table would change
#: the document's block structure, which the scroll anchoring relies on
#: staying put -- so the box is drawn with background and padding alone.
_PLACEHOLDER_TINT_MIX = 0.10
_PLACEHOLDER_PADDING = 10

#: GitHub's heading scale, as multiples of the body size, with its
#: `font-weight: 600`. Qt sizes headings with a legacy FontSizeAdjustment
#: instead, which lands every level at the body size here -- so h1 and h2
#: came out barely larger than the prose they head.
_HEADING_SCALE = {1: 2.0, 2: 1.5, 3: 1.25, 4: 1.0, 5: 0.875, 6: 0.85}
_HEADING_WEIGHT = 600

#: GitHub's monospace stack, minus the two entries Qt cannot reach: its
#: `ui-monospace`/`SF Mono` resolve through the browser rather than the font
#: database, so on macOS this starts at Menlo -- GitHub's own next choice --
#: and still names Consolas and Liberation Mono for Windows and Linux.
_MONO_STACK = ["Menlo", "Consolas", "Liberation Mono", "Courier New", "monospace"]


def _blend(a: QColor, b: QColor, t: float) -> QColor:
    """`a` moved `t` of the way toward `b`."""
    return QColor(round(a.red() + (b.red() - a.red()) * t),
                  round(a.green() + (b.green() - a.green()) * t),
                  round(a.blue() + (b.blue() - a.blue()) * t))


def _apply_rule_color(view):
    """Make the heading rules grey instead of Qt's default hard black.

    Qt draws a BlockTrailingHorizontalRulerWidth with the palette's
    WindowText role, NOT Text -- established by setting each role in turn
    and seeing which one moved the rule. In a QTextBrowser the document's
    own text is drawn with Text, so overriding WindowText recolours every
    rule and leaves the prose alone. Confirmed: with WindowText at #8b949e
    the rule is #8b949e and the body text is still black.

    Derived from the palette rather than hardcoded, so it stays a soft rule
    in a dark theme too.
    """
    palette = view.palette()
    grey = _blend(palette.text().color(), palette.base().color(), _RULE_FADE)
    palette.setColor(QPalette.ColorRole.WindowText, grey)
    view.setPalette(palette)


def _stripe_tables(doc, palette):
    """Tint alternating body rows of every table.

    Done per cell because Qt's CSS subset has no :nth-child, and because a
    document built by setMarkdown ignores setDefaultStyleSheet entirely --
    that only applies when Qt parses HTML.

    Row 0 is the header and keeps its own look; striping starts from the
    second body row so the first row under the header stays clear.
    """
    tint = _code_tint(palette)

    def tables_in(frame):
        for child in frame.childFrames():
            if isinstance(child, QTextTable):
                yield child
            yield from tables_in(child)

    border = _blend(palette.text().color(), palette.base().color(), _TABLE_BORDER_FADE)
    for table in tables_in(doc.rootFrame()):
        # GitHub gives every cell a 1px border and a little breathing room;
        # Qt's default table is tighter and heavier than that.
        tfmt = table.format()
        tfmt.setBorder(1)
        tfmt.setBorderBrush(border)
        tfmt.setBorderStyle(QTextFrameFormat.BorderStyle.BorderStyle_Solid)
        tfmt.setCellPadding(_TABLE_CELL_PADDING)
        tfmt.setCellSpacing(0)
        table.setFormat(tfmt)
        for row in range(2, table.rows(), 2):
            for col in range(table.columns()):
                cell = table.cellAt(row, col)
                fmt = cell.format()
                fmt.setBackground(tint)
                cell.setFormat(fmt)


def _code_tint(palette) -> QColor:
    """The code block's background: the pane's own base colour nudged a
    little toward its text colour.

    Derived from the palette rather than hardcoded, so it stays a subtle
    tint in a dark theme instead of a bright slab -- the tint tracks
    whichever way the contrast runs.
    """
    return _blend(palette.base().color(), palette.text().color(), _TINT_MIX)


#: URL scheme for a click-to-render placeholder. Not a real scheme -- the
#: pane intercepts it in anchorClicked and never navigates.
_RENDER_SCHEME = "bfsrender"

#: href of the status line's "render all" link.
_RENDER_ALL_HREF = "bfsrenderall"

#: Scheme for a remote image's stand-in link. The real URL rides in the
#: path. It gets its own scheme rather than being left as a plain http link
#: so the box can be applied by target: the docs are full of ordinary
#: prose links to wikipedia and the like, and boxing those would be wrong.
_REMOTE_SCHEME = "bfsremote"


#: What a click-to-render placeholder reads before it is clicked. Shared so
#: the label can be recovered by stripping it back off again.
_RENDER_PREFIX = "\u25b6 Render "

#: A rendering placeholder's trailing ellipsis grows by one dot a second.
#: Rendering an Example takes seconds and "render all" takes minutes, with
#: nothing else on screen moving, so without this the pane looks hung.
_ELLIPSIS_MS = 1000
_ELLIPSIS = ("", ".", "..", "...")

#: Width in cells of the little progress bar shown while an animated Example
#: renders. Ten reads as a bar at a glance and still resolves each 10%.
_BAR_CELLS = 10
#: Both from the Block Elements range, so a font that has one has the other
#: and they share a cell width -- mixing in a character from elsewhere makes
#: the bar visibly ragged as it fills.
_BAR_FULL = "\u2588"    # FULL BLOCK
_BAR_EMPTY = "\u2591"   # LIGHT SHADE


def progress_bar(fraction: float, cells: int = _BAR_CELLS) -> str:
    """A `fraction` (0..1) drawn as `cells` block characters."""
    filled = max(0, min(cells, round(fraction * cells)))
    return _BAR_FULL * filled + _BAR_EMPTY * (cells - filled)


def placeholder_markdown(md: str, base_dir: str, own_images_dir: str = "") -> tuple:
    """`md` with every image that is not on disk yet replaced by a
    click-to-render link, plus the list of those images' paths.

    `own_images_dir` ("images/masks/") is the directory docsgen writes THIS
    file's images to. An image below any other one belongs to a different
    source file -- BOSL2's masks.scad hand-writes
    `![Types of Roundovers](images/rounding/figure_1_1.png)` in four doc
    comments, pointing at figures rounding.scad owns. Rendering this file
    alone can never produce those, and offering a render link for them was a
    silent no-op: the click selected no ImageRequest, nothing rendered,
    nothing errored, and the placeholder came back unchanged. They are
    labelled instead, the same way a remote image is.

    Rendering every Example in a BOSL2 file up front costs minutes, and an
    image reference whose file does not exist renders as a broken-image
    icon -- so an unrendered document used to be a wall of broken links.
    A placeholder is both faster to show and honest about what it is.

    Images already rendered are left as images, so clicking one placeholder
    at a time accumulates a fully-rendered page.
    """
    import os
    import re

    pending = []

    def swap(m):
        alt, rel = m.group(1), m.group(2)
        label = alt.strip() or os.path.basename(rel)
        if rel.startswith(("http://", "https://")):
            # A remote image -- BOSL2's isosurface.scad embeds animated GIFs
            # straight from raw.githubusercontent.com. QTextBrowser does no
            # network fetching, so leaving these as images renders a broken
            # icon, and offering to "render" them would be a lie: there is
            # no Example behind them. An honest link that opens in a browser
            # is the most this pane can truthfully do.
            return f"[\U0001f517 {label} (remote image)]({_REMOTE_SCHEME}:{rel})"
        if os.path.exists(os.path.join(base_dir, rel)):
            return m.group(0)
        if own_images_dir and not rel.startswith(own_images_dir):
            # Owned by another source file; this preview cannot make it.
            owner = os.path.basename(os.path.dirname(rel))
            return f"\U0001f517 {label} (from {owner}.scad)" if owner else label
        pending.append(rel)
        return f"[{_RENDER_PREFIX}{label}]({_RENDER_SCHEME}:{rel})"

    return re.sub(r"!\[([^\]]*)\]\(([^)\s]+)\)", swap, md), pending


#: `ul, ol { padding-left: 2em }`. Qt's own default is a flat 40px per
#: level regardless of font size, which is half again as deep as GitHub at
#: this pane's 13pt and does not track a font-size change at all.
_LIST_INDENT_EM = 2


def _set_list_indent(doc):
    """Pull lists in to GitHub's depth.

    One document-level property rather than a walk over every list: Qt
    multiplies indentWidth by the list's nesting level itself, so setting
    it keeps nested lists proportional for free.
    """
    doc.setIndentWidth(_LIST_INDENT_EM * QFontInfo(doc.defaultFont()).pixelSize())


def heading_slug(text: str) -> str:
    """GitHub's own heading-to-anchor rule, which is what docsgen's links
    assume: lower-case, drop punctuation, spaces become hyphens.

    Runs of spaces are deliberately NOT collapsed. "Section: Adaptive
    Children Using `$` Variables" loses the backticks and the `$` but keeps
    both spaces around them, and the link docsgen emits really does read
    `#section-adaptive-children-using--variables`.
    """
    import re
    s = text.strip().lower()
    s = re.sub(r"[^\w\s-]", "", s)
    return s.replace(" ", "-")


def anchor_targets(doc) -> dict:
    """slug -> block number, for every heading in the document.

    Repeats get GitHub's `-1`, `-2` suffixes, since a file can document two
    sections with the same name.
    """
    targets, seen = {}, {}
    block = doc.begin()
    while block.isValid():
        if block.blockFormat().headingLevel():
            base = heading_slug(block.text())
            seen[base] = seen.get(base, 0) + 1
            slug = base if seen[base] == 1 else f"{base}-{seen[base] - 1}"
            targets[slug] = block.blockNumber()
        block = block.next()
    return targets


def _style_headings(doc):
    """Give level-1 and level-2 headings breathing room above and a rule
    below, the way a rendered wiki page presents them.

    The rule is Qt's own BlockTrailingHorizontalRulerWidth -- the very
    property its markdown reader sets on a `---` block -- applied to the
    heading block itself, so it is drawn by the same code path rather than
    faked with a border or an inserted empty block.

    Deeper headings (Module:/Function: entries, level 3+) are deliberately
    left alone: BOSL2 files carry dozens of them, and ruling every one turns
    the page into a ladder.
    """
    base_size = doc.defaultFont().pointSizeF()
    cursor = QTextCursor(doc)
    cursor.beginEditBlock()
    block = doc.begin()
    while block.isValid():
        fmt_in = block.blockFormat()
        level = fmt_in.headingLevel()
        if level in _HEADING_SCALE:
            # Size and weight first: every level gets GitHub's scale, not
            # just the two that are ruled.
            cursor.setPosition(block.position())
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock,
                                 QTextCursor.MoveMode.KeepAnchor)
            char = QTextCharFormat()
            char.setFontPointSize(base_size * _HEADING_SCALE[level])
            char.setFontWeight(_HEADING_WEIGHT)
            cursor.mergeCharFormat(char)
        if level in _HEADING_TOP_MARGIN:
            fmt = QTextBlockFormat(fmt_in)
            fmt.setTopMargin(_HEADING_TOP_MARGIN[level])
            fmt.setBottomMargin(_HEADING_RULE_GAP)
            fmt.setProperty(QTextFormat.Property.BlockTrailingHorizontalRulerWidth, 1)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(fmt)
        block = block.next()
    cursor.endEditBlock()


def _style_placeholders(doc, palette):
    """Box every render placeholder and remote-image stand-in.

    Found by the link target rather than the visible text, so the wording
    can change without silently losing the box -- and so ordinary prose
    links (the docs are full of them) are left alone.
    """
    tint = _blend(palette.base().color(), palette.text().color(),
                  _PLACEHOLDER_TINT_MIX)
    cursor = QTextCursor(doc)
    cursor.beginEditBlock()
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        is_placeholder = False
        while not it.atEnd():
            frag = it.fragment()
            href = frag.charFormat().anchorHref() if frag.isValid() else ""
            if href.startswith((_RENDER_SCHEME + ":", _REMOTE_SCHEME + ":")):
                is_placeholder = True
                break
            it += 1
        if is_placeholder:
            fmt = QTextBlockFormat(block.blockFormat())
            fmt.setBackground(tint)
            fmt.setLeftMargin(_PLACEHOLDER_PADDING)
            fmt.setRightMargin(_PLACEHOLDER_PADDING)
            fmt.setTopMargin(_PLACEHOLDER_PADDING)
            fmt.setBottomMargin(_PLACEHOLDER_PADDING)
            cursor.setPosition(block.position())
            cursor.setBlockFormat(fmt)
        block = block.next()
    cursor.endEditBlock()


def _style_code_blocks(doc, palette):
    """Give every code block a tinted, indented box.

    Qt's markdown reader renders a code block as plain monospace text with
    no background of its own, so this walks the finished document and
    applies the block format. Code blocks are found by Qt's own
    BlockCodeLanguage property -- set for indented and fenced blocks alike,
    and never for prose -- rather than by guessing from the font.

    Each line of a block is its own QTextBlock, so the tint is applied per
    line with zero spacing between them; they abut into one continuous box.
    The first and last line of a run carry the box's top and bottom
    padding.
    """
    tint = _code_tint(palette)
    runs, current = [], []
    block = doc.begin()
    while block.isValid():
        if block.blockFormat().hasProperty(QTextFormat.Property.BlockCodeLanguage):
            current.append(block)
        elif current:
            runs.append(current)
            current = []
        block = block.next()
    if current:
        runs.append(current)

    cursor = QTextCursor(doc)
    cursor.beginEditBlock()
    for run in runs:
        for i, blk in enumerate(run):
            fmt = QTextBlockFormat(blk.blockFormat())
            fmt.setBackground(tint)
            fmt.setLeftMargin(_CODE_PADDING)
            fmt.setRightMargin(_CODE_PADDING)
            # Padding lives on the outer lines only, so the run reads as one
            # box rather than a stack of separately-spaced strips.
            fmt.setTopMargin(_CODE_VERTICAL_PADDING if i == 0 else 0)
            fmt.setBottomMargin(_CODE_VERTICAL_PADDING if i == len(run) - 1 else 0)
            cursor.setPosition(blk.position())
            cursor.setBlockFormat(fmt)
            # Name the whole stack rather than one family, so this still
            # picks a real monospace face off macOS.
            cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock,
                                 QTextCursor.MoveMode.KeepAnchor)
            char = QTextCharFormat()
            char.setFontFamilies(_MONO_STACK)
            cursor.mergeCharFormat(char)
    cursor.endEditBlock()


def mark_rendering(doc, rels):
    """Turn every placeholder about to be rendered into a live label.

    `rels` is the list of images queued, or None for "render all". The
    block format is left alone, so the box stays; only the text and its
    link change, which also stops a second click queueing the same image
    again. Returns the targets write_rendering_text then drives.
    """
    targets = []
    block = doc.begin()
    while block.isValid():
        it = block.begin()
        while not it.atEnd():
            frag = it.fragment()
            href = frag.charFormat().anchorHref() if frag.isValid() else ""
            if href.startswith(_RENDER_SCHEME + ":"):
                rel = href[len(_RENDER_SCHEME) + 1:]
                if rels is None or rel in rels:
                    label = block.text().strip()
                    if label.startswith(_RENDER_PREFIX):
                        label = label[len(_RENDER_PREFIX):]
                    fmt = QTextCharFormat(frag.charFormat())
                    fmt.setAnchor(False)
                    fmt.setAnchorHref("")
                    fmt.setFontUnderline(False)
                    fmt.clearForeground()
                    targets.append((block.blockNumber(), f"Rendering {label}", fmt))
                break
            it += 1
        block = block.next()
    # Collected first, then written by the caller: editing inside the walk
    # would be rewriting the very blocks it is iterating.
    return targets


def write_rendering_text(doc, targets, dots: int, suffix: str = "",
                          ellipsis: bool = True):
    """Rewrite each marked block with `suffix` and `dots` trailing dots.

    `ellipsis=False` drops the dots: a progress bar already shows the render
    is alive, and a tail that grows and resets underneath it just makes the
    line jitter.
    """
    cursor = QTextCursor(doc)
    cursor.beginEditBlock()
    for number, text, fmt in targets:
        block = doc.findBlockByNumber(number)
        if not block.isValid():
            continue
        cursor.setPosition(block.position())
        cursor.setPosition(block.position() + block.length() - 1,
                           QTextCursor.MoveMode.KeepAnchor)
        tail = _ELLIPSIS[dots % len(_ELLIPSIS)] if ellipsis else ""
        cursor.insertText(text + suffix + tail, fmt)
    cursor.endEditBlock()


#: How often the animation clock ticks. Not the frame rate -- each image
#: keeps its own delay and advances when that much has accumulated, so one
#: timer drives any mix of speeds.
_ANIM_TICK_MS = 40


class _ApngPlayer:
    """One animated image in the document.

    docsgen writes Spin/Anim examples as APNG, and QTextDocument animates
    nothing at all -- Qt's image reader hands it frame 0 and stops. So the
    document keeps referring to the same image URL and this swaps what that
    URL resolves to, one frame at a time.

    Frames are decoded on demand and then kept: a 36-frame 320x240 example
    is ~11MB decoded but only ~170KB compressed, so decoding everything up
    front would stall the first tick and charge full price for an animation
    the user may never scroll to.
    """

    def __init__(self, url, frames, delay_ms):
        self.url = url
        self._encoded = frames
        self._decoded = [None] * len(frames)
        self.delay = max(_ANIM_TICK_MS, delay_ms)
        self.elapsed = 0
        self.index = 0

    def advance(self, dt):
        """The next frame, or None if this image is not due yet."""
        self.elapsed += dt
        if self.elapsed < self.delay:
            return None
        self.elapsed = 0
        self.index = (self.index + 1) % len(self._encoded)
        if self._decoded[self.index] is None:
            self._decoded[self.index] = QImage.fromData(self._encoded[self.index])
        return self._decoded[self.index]


class _DocsWorker(QObject):
    """Lives on the pane's worker thread; owns every docsgen call."""
    ready = Signal(object)      # belfryscad.docsgen.preview.DocsPreview
    failed = Signal(str)
    # images done, images to render, frame of the one in flight, its frames
    # (the last two are 0 when the current image is not an animation)
    progress = Signal(int, int, int, int)

    request = Signal(str, str, object)   # source_text, src_file, image selection

    def __init__(self):
        super().__init__()
        self.request.connect(self._build, Qt.ConnectionType.QueuedConnection)

    def _build(self, source_text: str, src_file: str, images):
        """`images` is None for every image, [] for none, or a list of
        specific image paths."""
        from belfryscad.docsgen.preview import build_preview
        try:
            # Emitted from this thread, received on the GUI thread: the
            # connection is queued, so the label updates between renders
            # without the worker ever touching a widget.
            self.ready.emit(build_preview(source_text, src_file,
                                           gen_images=images != [], images=images,
                                           progress=self.progress.emit))
        except Exception as e:      # a broken preview must never take the app down
            self.failed.emit(f"{type(e).__name__}: {e}")


class DocsPane(QWidget):
    """Rendered docs on top, the parser's complaints underneath."""

    goto_line = Signal(int)         # a clicked error's line in the source
    refresh_requested = Signal()    # the Refresh button; MainWindow supplies the text

    def __init__(self, parent=None):
        super().__init__(parent)

        self._view = QTextBrowser()
        self._view.setOpenExternalLinks(False)
        self._view.setOpenLinks(False)

        # The message goes in its own scrollable pane rather than a column:
        # a failed example dumps its whole script and a full evaluator
        # trace, and one elided line of that told the reader nothing.
        self._error_text = QTextBrowser()
        self._error_text.setLineWrapMode(QTextBrowser.LineWrapMode.NoWrap)

        self._errors = QTreeWidget()
        self._errors.setHeaderLabels(["Line", "Level"])
        self._errors.setRootIsDecorated(False)
        self._errors.setColumnWidth(0, 60)
        self._errors.itemActivated.connect(self._on_error_activated)
        self._errors.itemClicked.connect(self._on_error_activated)
        self._errors.currentItemChanged.connect(
            lambda cur, _prev: self._show_error_detail(cur))

        # List left, message right -- the usual master/detail reading
        # order. The list is the narrow half.
        self._error_pane = QSplitter(Qt.Orientation.Horizontal)
        self._error_pane.addWidget(self._errors)
        self._error_pane.addWidget(self._error_text)
        self._error_pane.setStretchFactor(0, 1)
        self._error_pane.setStretchFactor(1, 3)
        # Hidden until something actually goes wrong -- a clean file should
        # not carry an empty list around under its docs.
        self._error_pane.setVisible(False)

        self._status = QLabel("No preview yet.")
        self._refresh_btn = QPushButton("Refresh")
        # Through the pane rather than straight to the signal: only an
        # explicit Refresh throws the rendered images away. The same
        # refresh() runs when the dock is shown or a file opens, and those
        # must not cost the user every image they have already rendered.
        self._refresh_btn.clicked.connect(self._on_refresh_clicked)
        # "Render all" is a link in the status line rather than a button:
        # it belongs with the sentence that says how many images are
        # outstanding, and it only applies when some are.
        self._status.setTextFormat(Qt.TextFormat.RichText)
        self._status.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextBrowserInteraction)
        self._status.linkActivated.connect(self._on_status_link)

        # The folder the file is meant to end up in. A docs build takes a lot
        # from where a file lives -- the .openscad_docsgen_rc above it, the
        # folder its examples run in, the library a checkout stands for, its
        # siblings for cross-file links -- so a file written somewhere else,
        # or not saved yet, previews wrongly until it is moved. This lets it
        # preview as if it were already there (docsgen.preview.planned_path).
        self._folder_btn = QToolButton()
        self._folder_btn.setText("Folder")
        self._folder_btn.setPopupMode(QToolButton.ToolButtonPopupMode.InstantPopup)
        folder_menu = QMenu(self._folder_btn)
        folder_menu.addAction("Preview As If In Folder…", self._choose_target_folder)
        self._use_own_folder_act = folder_menu.addAction("Use the File's Own Folder", self._clear_target_folder)
        self._folder_btn.setMenu(folder_menu)
        #: Real path ("" for an unsaved buffer) -> the folder it is previewed in.
        self._targets = self._load_targets()
        #: The real path of the file being shown, as the main window gave it.
        self._real_path = ""
        self._update_folder_button()

        # Text size, as buttons in the pane rather than only a preference:
        # the reader wants it bigger while they are reading, not after a
        # trip to a dialog (#465). Persisted all the same.
        self._smaller_btn = QPushButton("A\u2212")
        self._bigger_btn = QPushButton("A+")
        for b in (self._smaller_btn, self._bigger_btn):
            # Never narrower than the style wants, nor than the label plus a
            # bezel's worth of margin. A hard-coded 36 clipped the text on
            # macOS, and an offscreen sizeHint does not report Aqua's real
            # metrics -- so the floor is computed rather than guessed.
            b.setMinimumWidth(max(b.sizeHint().width(),
                                  b.fontMetrics().horizontalAdvance(b.text()) + 28))
        self._smaller_btn.clicked.connect(
            lambda: self.set_font_size(self.font_size() - 1))
        self._bigger_btn.clicked.connect(
            lambda: self.set_font_size(self.font_size() + 1))

        top = QHBoxLayout()
        top.setContentsMargins(4, 4, 4, 0)
        top.addWidget(self._refresh_btn)
        top.addWidget(self._folder_btn)
        top.addWidget(self._smaller_btn)
        top.addWidget(self._bigger_btn)
        top.addWidget(self._status, 1)

        split = QSplitter(Qt.Orientation.Vertical)
        split.addWidget(self._view)
        split.addWidget(self._error_pane)
        split.setStretchFactor(0, 4)
        split.setStretchFactor(1, 1)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addLayout(top)
        layout.addWidget(split, 1)

        self._thread = QThread(self)
        self._thread.setStackSize(EVAL_STACK_BYTES)
        self._worker = _DocsWorker()
        self._worker.moveToThread(self._thread)
        self._worker.ready.connect(self._on_ready)
        self._worker.failed.connect(self._on_failed)
        self._worker.progress.connect(self._on_progress)
        self._thread.start()

        self._update_font_buttons()
        self._apply_font_size()

        self._busy = False
        self._pending = None
        #: Last (text, path) built, so a placeholder click can rebuild the
        #: same content with one more image rendered.
        self._last_source = None
        #: Last preview built, so a font-size change can rebuild from it.
        self._last_preview = None
        #: Image paths shown as placeholders in the current document.
        self._pending_images = []
        #: Where to put the view back after a rebuild -- see _capture_scroll.
        self._scroll_anchor = None

        #: The library this file belongs to, and whether previewing it
        #: needs the name redirected. Set per refresh(); see libshim.
        self._library_as = None
        self._library_shimmed = False

        #: Set by the Refresh button alone; consumed by the next refresh().
        self._invalidate_next = False
        #: slug -> block number for the current document, built on demand.
        self._anchors = None

        #: Placeholders currently reading "Rendering ...", as
        #: (block number, text without dots, char format).
        self._rendering = []
        self._dots = 0
        # (frame, frames) of the image currently rendering; (0, 0) when the
        # current one is a still or nothing is rendering.
        self._frame = (0, 0)
        self._dots_timer = QTimer(self)
        self._dots_timer.setInterval(_ELLIPSIS_MS)
        self._dots_timer.timeout.connect(self._on_dots_tick)

        #: Animated images in the current document -- see _ApngPlayer.
        self._players = []
        self._anim_timer = QTimer(self)
        self._anim_timer.setInterval(_ANIM_TICK_MS)
        self._anim_timer.timeout.connect(self._on_anim_tick)

        self._view.anchorClicked.connect(self._on_anchor_clicked)
        # Custom rather than an overridden contextMenuEvent: the standard
        # menu (Copy, Select All) is still built and only added to, so a
        # plain QTextBrowser instance needs no subclass.
        self._view.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self._view.customContextMenuRequested.connect(self._on_context_menu)

    # -- driving -------------------------------------------------------

    def _on_anchor_clicked(self, url):
        """A placeholder click renders just that one image; every other link
        is left alone (the docs are full of real cross-references)."""
        text = url.toString()
        # A same-file link: `[cuboid](#module-cuboid)`, of which a BOSL2
        # file has hundreds. Qt's markdown reader gives headings no anchor
        # names of their own, so scrollToAnchor has nothing to find and the
        # slug has to be matched against the headings directly.
        if url.fragment() and not url.path():
            self._scroll_to_anchor(url.fragment())
            return
        if url.scheme() == _REMOTE_SCHEME:
            # The real URL rides in the path; hand it to the browser, since
            # this pane cannot fetch over the network. A doc comment writes
            # it, so only a web link goes through.
            open_web_link(QUrl(text[len(_REMOTE_SCHEME) + 1:]))
            return
        if open_web_link(url):
            return
        if url.scheme() != _RENDER_SCHEME:
            return
        rel = url.path() or url.toString()[len(_RENDER_SCHEME) + 1:]
        if self._last_source:
            text, path = self._live_source()
            self._queue(text, path, [rel])

    def _image_rel_at(self, pos):
        """Document-relative path of the image under `pos`, or None.

        The path is the one written in the markdown (`images/<lib>/<x>.png`),
        which is what `_queue`'s image list and the render placeholders use,
        so it can be handed straight back to either.
        """
        cursor = self._view.cursorForPosition(pos)
        fmt = cursor.charFormat()
        if not fmt.isImageFormat():
            # cursorForPosition lands BETWEEN two characters, so an image
            # sitting to the right of that gap is the next character, not
            # the format of the one behind it.
            cursor.movePosition(QTextCursor.MoveOperation.NextCharacter,
                                 QTextCursor.MoveMode.KeepAnchor)
            fmt = cursor.charFormat()
        if not fmt.isImageFormat():
            return None
        return fmt.toImageFormat().name() or None

    def build_context_menu(self, pos) -> QMenu:
        """The view's menu for `pos`, standard entries plus our own.

        Split from `_on_context_menu` so it can be inspected without
        exec()-ing anything: a QMenu.exec() cannot be monkeypatched and
        blocks the event loop, which makes the assembled menu untestable
        any other way.
        """
        menu = self._view.createStandardContextMenu(pos)
        rel = self._image_rel_at(pos)
        if rel and self._last_source and not self._busy:
            menu.addSeparator()
            act = menu.addAction("Re-render This Image")
            act.triggered.connect(lambda _checked=False, rel=rel: self._rerender_image(rel))
        return menu

    def _on_context_menu(self, pos):
        self.build_context_menu(pos).exec(self._view.viewport().mapToGlobal(pos))

    def _rerender_image(self, rel: str):
        """Force one already-rendered Example/Figure to be rendered again.

        Needed because the image cache is keyed by the source file's path
        and contents, so a change to the RENDERER leaves every cached image
        in place and the pane keeps showing the old picture with no way to
        say otherwise short of Refresh, which discards the whole file's
        images and costs minutes to rebuild on a BOSL2-sized library.
        """
        from belfryscad.docsgen.preview import invalidate_image
        text, path = self._live_source()
        invalidate_image(path, rel)
        self._queue(text, path, [rel])

    # Set by the main window to return (text, path) of the tab being shown.
    # The pane is not rebuilt on every keystroke (see refresh), so the text it
    # was last built from goes stale as the user types; an action that renders
    # asks for the live buffer instead (#565: Example(3D) -> Example(3D,Med),
    # then Re-render, rendered the old options until a tab switch refreshed).
    source_fn = None

    def _live_source(self):
        """The editor's current (text, planned path), falling back to the
        last build's."""
        live = self.source_fn() if self.source_fn else None
        if live:
            planned = self._planned(live[1] or "")
            if planned:
                self._last_source = (live[0], planned)
        return self._last_source

    def _on_status_link(self, href: str):
        if href == _RENDER_ALL_HREF:
            self._render_all()

    def _render_all(self):
        if self._last_source:
            text, path = self._live_source()
            self._queue(text, path, None)   # None == render every image

    def _capture_scroll(self):
        """(block number, its offset above the viewport top) for the first
        block currently on screen, or None.

        Anchoring on a BLOCK rather than the raw scrollbar value is what
        makes rendering an image hold position: swapping a one-line
        placeholder for a 240px image changes every pixel offset below it,
        but not the block numbering -- `![alt](x)` and `[Render x](...)` are
        both a single paragraph, so block N stays block N.
        """
        layout = self._view.document().documentLayout()
        top = self._view.verticalScrollBar().value()
        block = self._view.document().begin()
        while block.isValid():
            rect = layout.blockBoundingRect(block)
            if rect.bottom() > top:
                return block.blockNumber(), rect.top() - top
            block = block.next()
        return None

    def _restore_scroll(self, anchor):
        """Put the anchored block back where it was on screen."""
        if anchor is None:
            return
        number, offset = anchor
        block = self._view.document().findBlockByNumber(number)
        if not block.isValid():
            return
        rect = self._view.document().documentLayout().blockBoundingRect(block)
        self._view.verticalScrollBar().setValue(int(round(rect.top() - offset)))

    def _queue(self, source_text: str, src_file: str, images):
        # Rendering an image rebuilds the whole document, which would
        # otherwise snap the reader back to the top. A plain refresh (new
        # file, new tab) genuinely should start at the top, so only an
        # image render captures an anchor.
        self._scroll_anchor = self._capture_scroll() if images != [] else None
        # `images == []` is a plain refresh, which renders nothing and
        # replaces the document wholesale, so there is nothing to mark.
        if images != []:
            self._mark_rendering(images)
        self._pending = (source_text, src_file, images)
        if not self._busy:
            self._start_pending()

    # -- target folder ----------------------------------------------------

    _TARGETS_KEY = "docs/targetFolders"

    @classmethod
    def _load_targets(cls) -> dict:
        """Saved files' chosen folders, kept across sessions."""
        import json
        from belfryscad.settings import app_settings
        try:
            data = json.loads(app_settings().value(cls._TARGETS_KEY, "{}") or "{}")
        except (TypeError, ValueError):
            return {}
        return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}

    def _save_targets(self):
        import json
        from belfryscad.settings import app_settings
        # An unsaved buffer's choice is for this session only: "" names no file.
        app_settings().setValue(self._TARGETS_KEY, json.dumps({k: v for k, v in self._targets.items() if k}))

    def target_folder(self, real_path: str) -> str | None:
        return self._targets.get(real_path or "")

    def _planned(self, real_path: str) -> str:
        from belfryscad.docsgen.preview import planned_path
        return planned_path(real_path, self.target_folder(real_path))

    def _choose_target_folder(self):
        import os.path
        start = self.target_folder(self._real_path) or os.path.dirname(self._real_path) or os.path.expanduser("~")
        folder = QFileDialog.getExistingDirectory(self, "Preview As If In Folder", start)
        if not folder:
            return
        self._set_target_folder(self._real_path, folder)

    def _clear_target_folder(self):
        self._set_target_folder(self._real_path, None)

    def _set_target_folder(self, real_path: str, folder: str | None):
        import os.path
        key = real_path or ""
        # Choosing the file's own folder is the same as choosing none.
        if folder and real_path and os.path.normcase(os.path.abspath(folder)) == \
                os.path.normcase(os.path.dirname(os.path.abspath(real_path))):
            folder = None
        if folder:
            self._targets[key] = folder
        else:
            self._targets.pop(key, None)
        self._save_targets()
        self._update_folder_button()
        self.refresh_requested.emit()

    def _update_folder_button(self):
        import os.path
        folder = self.target_folder(self._real_path)
        self._use_own_folder_act.setEnabled(bool(folder) and bool(self._real_path))
        if folder:
            self._folder_btn.setText(f"Folder: {os.path.basename(os.path.normpath(folder)) or folder}")
            self._folder_btn.setToolTip(f"Previewing as if this file were in\n{folder}")
        else:
            self._folder_btn.setText("Folder")
            self._folder_btn.setToolTip(
                "Preview as if the file were in another folder -- the one it will be "
                "placed in -- so that folder's .openscad_docsgen_rc, library and "
                "neighboring files are used.")

    def refresh(self, source_text: str, src_file: str):
        """Rebuild the preview for `source_text`. Safe to call on every
        keystroke: a request arriving mid-build replaces any other waiting
        request rather than queueing behind it.

        `src_file` is the file's real path ("" for an unsaved buffer); the
        preview is built for its planned path (see _planned)."""
        self._real_path = src_file or ""
        self._update_folder_button()
        src_file = self._planned(self._real_path)
        if not src_file:
            self._status.setText("Save the file first, or choose a Folder to preview it in "
                                 "— the preview needs a name and folder.")
            return
        if self._invalidate_next:
            from belfryscad.docsgen.preview import invalidate_cache
            dropped = invalidate_cache(src_file)
            self._status.setText(f"Discarded {dropped} rendered image{'' if dropped == 1 else 's'}…")
        self._invalidate_next = False
        # Examples include this library by name, so one being edited outside
        # the libraries folder would otherwise render against the installed
        # copy. libshim redirects the name for the duration of each example;
        # this is only so the status line can say so.
        import os.path
        from belfryscad.libshim import detect
        found = detect(os.path.dirname(src_file), source_text.splitlines())
        self._library_as = found[0] if found else None
        # A checkout already named after its library is resolved correctly
        # without any help, and saying so would be noise.
        self._library_shimmed = bool(
            found and os.path.basename(os.path.abspath(found[1])) != found[0])
        # A plain refresh renders nothing: the document appears at once with
        # a placeholder per example, and images are rendered on demand.
        self._last_source = (source_text, src_file)
        self._queue(source_text, src_file, [])

    # The pane's own text size. Documentation is prose read at length, and
    # the app's default UI size is set for labels and menus -- #465.
    _FONT_MIN, _FONT_MAX = 6, 36

    def font_size(self) -> int:
        """The point size the pane renders at. 0 means "whatever the
        application default is", which is what a fresh install wants."""
        stored = load_preference("docs/fontSize", int)
        if stored:
            return max(self._FONT_MIN, min(self._FONT_MAX, stored))
        return round(QApplication.font().pointSizeF()) or 12

    def set_font_size(self, points: int):
        """Render at `points` and rebuild, keeping the reader's place.

        The rebuild costs no parse and no image render: it is the same
        formatting pass over the markdown already in hand and whatever
        images are already on disk, which is exactly what a placeholder
        click does. Headings scale with it because `_style_headings`
        derives their sizes from the document's default font."""
        points = max(self._FONT_MIN, min(self._FONT_MAX, points))
        if points == self.font_size():
            return
        save_preferences({"docs/fontSize": points})
        self._update_font_buttons()
        if self._last_preview is None:
            self._apply_font_size()
            return
        self._scroll_anchor = self._capture_scroll()
        self._build_document(self._last_preview)
        self._restore_scroll(self._scroll_anchor)
        self._scroll_anchor = None

    def _apply_font_size(self):
        font = QFont(self._view.document().defaultFont())
        font.setPointSize(self.font_size())
        self._view.document().setDefaultFont(font)
        # The error pane shows evaluator traces the same eyes have to read.
        self._error_text.document().setDefaultFont(font)

    def _update_font_buttons(self):
        size = self.font_size()
        self._smaller_btn.setEnabled(size > self._FONT_MIN)
        self._bigger_btn.setEnabled(size < self._FONT_MAX)
        for b in (self._smaller_btn, self._bigger_btn):
            b.setToolTip(f"Text size ({size} pt)")

    def _on_refresh_clicked(self):
        self._invalidate_next = True
        self.refresh_requested.emit()

    def _frame_bar(self) -> str:
        """A little progress bar through an animated Example's frames, or "".

        A bar rather than "26 of 36" or "73%": the reader wants one thing
        from this -- how much longer -- and a bar answers it without asking
        them to read a number at all. Counted on the frame STARTING, so it
        fills completely as the last frame renders rather than stopping a
        cell short.
        """
        frame, frames = self._frame
        return progress_bar(frame / frames) if frames > 1 else ""

    def _label_bar(self) -> str:
        """"  <bar>" for the in-document label, or "".

        Only when exactly one image is queued: with several, the progress
        signal says how many are done but not WHICH block the frames belong
        to, and putting the bar on the wrong Example would be worse than
        leaving it off. The status line carries it in every case.
        """
        bar = self._frame_bar() if len(self._rendering) == 1 else ""
        return f"  {bar}" if bar else ""

    def _on_progress(self, done: int, total: int, frame: int = 0, frames: int = 0):
        """Count up as each image lands.

        A "render all" over a big BOSL2 file is minutes of work; without a
        count the pane just says "Building preview…" the whole way and
        gives no sense of whether it is nearly done. Silent when there are
        no images to render, which is the ordinary refresh.
        """
        self._frame = (frame, frames)
        if total:
            # One animated Example is a single unit of `total` but dozens of
            # renders, so without the frame count a Spin example sits at
            # "1 of 1" for its whole duration and reads as hung.
            if frames > 1:
                # `done` counts FINISHED images, so mid-animation it is one
                # behind: "0 of 1" reads as nothing being worked on. Count
                # the one in flight instead.
                self._status.setText(
                    f"Building preview… ({done + 1} of {total})  "
                    f"{self._frame_bar()}")
            else:
                self._status.setText(f"Building preview… ({done} of {total})")
        if self._rendering:
            # Repaint the in-document label now rather than waiting for the
            # next dots tick, so the frame number tracks the render.
            bar = self._label_bar()
            write_rendering_text(self._view.document(), self._rendering,
                                  self._dots, bar, ellipsis=not bar)

    def _start_pending(self):
        args, self._pending = self._pending, None
        if args is None:
            return
        self._busy = True
        self._status.setText("Building preview…")
        self._worker.request.emit(*args)

    def _on_ready(self, preview):
        self._busy = False
        self._clear_rendering()
        #: Kept so a font-size change can rebuild the document without going
        #: back to the worker: the build is pure formatting over markdown
        #: and whatever images are already on disk.
        self._last_preview = preview
        self._build_document(preview)
        self._show_errors(preview.errors)
        # After the document has been laid out with its final formats, so
        # the anchored block's geometry is the one actually on screen.
        self._restore_scroll(self._scroll_anchor)
        self._scroll_anchor = None
        self._scan_animations()
        self._start_pending()

    def _build_document(self, preview):
        from belfryscad.docsgen.preview import markdown_for_qt
        self._anchors = None      # rebuilt on the next anchor click
        self._apply_font_size()

        # Relative image links resolve against the directory the generated
        # .md file would have sat in.
        self._view.setSearchPaths([preview.base_dir])
        self._view.document().setBaseUrl(QUrl.fromLocalFile(preview.base_dir + "/"))
        if preview.markdown:
            own_images = ""
            if self._last_source:
                import os as _os
                stem = _os.path.splitext(_os.path.basename(self._last_source[1]))[0]
                own_images = f"images/{stem}/"
            md, self._pending_images = placeholder_markdown(
                markdown_for_qt(preview.markdown), preview.base_dir, own_images)
            # document().setMarkdown, not the widget's one-argument
            # setMarkdown: the GitHub dialect is what renders the argument
            # tables, and only the document-level call accepts it.
            self._view.document().setMarkdown(
                md, QTextDocument.MarkdownFeature.MarkdownDialectGitHub)
            _apply_rule_color(self._view)
            _set_list_indent(self._view.document())
            _style_headings(self._view.document())
            _style_code_blocks(self._view.document(), self._view.palette())
            _stripe_tables(self._view.document(), self._view.palette())
            _style_placeholders(self._view.document(), self._view.palette())
        else:
            self._pending_images = []
            self._view.setMarkdown(
                "*No documentation blocks found.*\n\n"
                "A documented file starts with a `// LibFile:` or `// File:` "
                "block. See the openscad_docsgen WRITING_DOCS guide.")

    def _on_failed(self, message: str):
        self._busy = False
        self._clear_rendering()
        self._anim_timer.stop()
        self._players = []
        self._view.setMarkdown(f"**The preview could not be built.**\n\n    {message}")
        self._show_errors([])
        self._status.setText("Preview failed.")
        self._start_pending()

    def _scroll_to_anchor(self, name: str):
        """Put the heading `name` refers to at the top of the view."""
        if self._anchors is None:
            self._anchors = anchor_targets(self._view.document())
        number = self._anchors.get(name)
        if number is None:
            # BOSL2 has a couple of links to headings that do not exist;
            # they are broken on the published wiki too. Staying put is
            # better than scrolling somewhere arbitrary.
            self._status.setText(f"No heading here matches “{name}”.")
            return
        block = self._view.document().findBlockByNumber(number)
        if not block.isValid():
            return
        rect = self._view.document().documentLayout().blockBoundingRect(block)
        self._view.verticalScrollBar().setValue(int(round(rect.top())))

    # -- "Rendering ..." feedback ---------------------------------------

    def _mark_rendering(self, rels):
        self._rendering = mark_rendering(self._view.document(), rels)
        self._dots = 0
        self._frame = (0, 0)
        write_rendering_text(self._view.document(), self._rendering, self._dots)
        if self._rendering:
            self._dots_timer.start()

    def _on_dots_tick(self):
        self._dots = (self._dots + 1) % len(_ELLIPSIS)
        bar = self._label_bar()
        write_rendering_text(self._view.document(), self._rendering, self._dots,
                              bar, ellipsis=not bar)

    def _clear_rendering(self):
        self._dots_timer.stop()
        self._rendering = []
        self._frame = (0, 0)

    # -- animation -----------------------------------------------------

    def _scan_animations(self):
        """Find the document's animated images and start the clock.

        Images are found in the finished document rather than in the
        markdown, so a still PNG and an APNG can look identical in the
        source -- only the file itself says which it is.
        """
        from belfryscad.png_writer import read_apng_frames

        self._players = []
        doc = self._view.document()
        seen = set()
        block = doc.begin()
        while block.isValid():
            it = block.begin()
            while not it.atEnd():
                fmt = it.fragment().charFormat()
                if fmt.isImageFormat():
                    name = fmt.toImageFormat().name()
                    if name and name not in seen:
                        seen.add(name)
                        url = doc.baseUrl().resolved(QUrl(name))
                        if url.isLocalFile():
                            frames, delay = read_apng_frames(url.toLocalFile())
                            if frames:
                                self._players.append(_ApngPlayer(url, frames, delay))
                it += 1
            block = block.next()

        if self._players:
            self._anim_timer.start()
        else:
            self._anim_timer.stop()

    def _on_anim_tick(self):
        doc = self._view.document()
        changed = False
        for player in self._players:
            frame = player.advance(_ANIM_TICK_MS)
            if frame is not None:
                # addResource keys on the resolved URL, which is what
                # QTextDocument.resource looks the image up by when it
                # paints. Replacing it is enough; the document itself is
                # untouched, so no relayout and no lost scroll position.
                doc.addResource(QTextDocument.ResourceType.ImageResource,
                                player.url, frame)
                changed = True
        if changed:
            self._view.viewport().update()

    # -- errors --------------------------------------------------------

    def _show_errors(self, errors):
        self._errors.clear()
        self._error_text.clear()
        rows = sorted(errors, key=lambda e: (_LEVEL_ORDER.get(e[3], 9), e[1]))
        for _file, line, msg, level in rows:
            item = QTreeWidgetItem([str(line), str(level).capitalize()])
            item.setData(0, Qt.ItemDataRole.UserRole, int(line))
            item.setData(1, Qt.ItemDataRole.UserRole, str(msg))
            self._errors.addTopLevelItem(item)
        self._error_pane.setVisible(bool(rows))
        if rows:
            self._errors.setCurrentItem(self._errors.topLevelItem(0))

        counts = {}
        for _f, _l, _m, level in errors:
            counts[level] = counts.get(level, 0) + 1
        if counts:
            self._status.setText(", ".join(
                f"{n} {name}{'s' if n != 1 else ''}"
                for name, n in sorted(counts.items(), key=lambda kv: _LEVEL_ORDER.get(kv[0], 9))))
        else:
            self._status.setText("Documentation is valid.")
        if self._library_shimmed:
            self._status.setText(
                f"{self._status.text()} &nbsp; Examples resolve "
                f"<b>{self._library_as}</b> to this folder.")
        if self.target_folder(self._real_path):
            import html, os.path
            folder = self.target_folder(self._real_path)
            self._status.setText(
                f"{self._status.text()} &nbsp; As if in "
                f"<b>{html.escape(os.path.basename(os.path.normpath(folder)) or folder)}</b>.")
        if self._pending_images:
            n = len(self._pending_images)
            plural = "s" if n != 1 else ""
            self._status.setText(
                f"{self._status.text()} &nbsp; {n} image{plural} not rendered — click one, or "
                f'<a href="{_RENDER_ALL_HREF}">render all {n}</a>.')

    def _show_error_detail(self, item):
        """The selected entry's message, in full."""
        self._error_text.setPlainText(
            "" if item is None else str(item.data(1, Qt.ItemDataRole.UserRole) or ""))

    def _on_error_activated(self, item: QTreeWidgetItem, _column: int = 0):
        line = item.data(0, Qt.ItemDataRole.UserRole)
        if line:
            self.goto_line.emit(int(line))

    # -- teardown ------------------------------------------------------

    def shutdown(self):
        """Stop the worker thread. Called from MainWindow.closeEvent -- a
        running QThread at interpreter exit aborts the process."""
        self._thread.quit()
        self._thread.wait(5000)
