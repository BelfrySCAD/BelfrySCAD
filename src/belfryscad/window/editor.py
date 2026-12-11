import os
import re
import sys

from belfryscad.drop_files import statement_for
from belfryscad.qt_positions import byte_column_to_qt, qt_length, to_index, to_qt
from belfryscad.scad_templates import expand as expand_template

from PySide6.QtWidgets import (
    QPlainTextEdit, QWidget, QTextEdit,
    QLineEdit, QPushButton, QLabel, QHBoxLayout, QVBoxLayout,
    QMenu, QCompleter, QApplication, QMessageBox, QStyle, QToolTip, QFrame,
    QAbstractSlider,
)
from PySide6.QtGui import (
    QSyntaxHighlighter, QTextCharFormat, QColor, QFont,
    QPainter, QTextFormat, QPainterPath, QKeySequence, QTextCursor,
    QAction, QFontMetricsF, QTextDocument, QPixmap, QIcon, QPen,
    QDesktopServices, QPalette,
)
from PySide6.QtCore import (
    Qt, QRect, QSize, QRegularExpression, QPoint, QPointF, QEvent, Signal,
    QStringListModel, QUrl,
)

from belfryscad.window import cursors
from belfryscad.window.ui_colors import (
    bookmark_pill_colors,
    execution_line_color, find_bar_bg, find_match_colors, find_no_match_colors,
    fold_arrow_color, guide_colors, gutter_colors, on_appearance_change,
    whitespace_marker_color,
    syntax_colors,
)


def _compute_fold_regions(doc) -> dict[int, int]:
    """Scan for foldable regions.  Returns {open_block_number: close_block_number}.

    Two passes:
    1. Explicit delimiter matching — {…} (…) […]; region created only when
       opener and closer are on different lines.
    2. Indentation continuation — any non-empty line followed by at least one
       non-empty line that is strictly more indented.  Covers function bodies,
       ternary chains, nested list comprehensions, etc.  setdefault ensures
       delimiter regions from pass 1 take precedence.
    """
    regions: dict[int, int] = {}
    brace_stack: list[int] = []
    paren_stack: list[int] = []
    bracket_stack: list[int] = []

    # Pass 1: explicit delimiter matching
    block = doc.begin()
    while block.isValid():
        bn = block.blockNumber()
        text = block.text()
        ci = text.find("//")
        if ci >= 0:
            text = text[:ci]
        for ch in text:
            if ch == "{":
                brace_stack.append(bn)
            elif ch == "}" and brace_stack:
                start = brace_stack.pop()
                if start != bn:
                    regions[start] = bn
            elif ch == "(":
                paren_stack.append(bn)
            elif ch == ")" and paren_stack:
                start = paren_stack.pop()
                if start != bn:
                    regions[start] = bn
            elif ch == "[":
                bracket_stack.append(bn)
            elif ch == "]" and bracket_stack:
                start = bracket_stack.pop()
                if start != bn:
                    regions[start] = bn
        block = block.next()

    # Pass 2: indentation-based continuation folds
    block = doc.begin()
    while block.isValid():
        bn = block.blockNumber()
        raw = block.text()
        if raw.strip():
            base_indent = len(raw) - len(raw.lstrip())
            nxt = block.next()
            last_bn = None
            while nxt.isValid():
                ntext = nxt.text()
                if ntext.strip():
                    n_indent = len(ntext) - len(ntext.lstrip())
                    if n_indent <= base_indent:
                        break
                    last_bn = nxt.blockNumber()
                nxt = nxt.next()
            if last_bn is not None and last_bn > bn:
                regions.setdefault(bn, last_bn)
        block = block.next()

    return regions


def _draw_vline_avoiding_cursor(painter: QPainter, x: int, y_top: float, y_bottom: float,
                                 cursor_rect: QRect):
    """Draw a vertical guide line from y_top to y_bottom at column x, minus
    whatever vertical span cursor_rect covers at that x -- both
    _IndentGuides and _ColumnGuide are raised child widgets of the
    viewport, so their solid guide-line pixels paint *over* the text
    cursor (a child can't be told to render behind its own parent's
    content, only reordered among siblings), otherwise fully hiding the
    blinking caret whenever a guide happens to land on top of it."""
    y_top, y_bottom = round(y_top), round(y_bottom)
    # The cursor only carves a notch out of a segment it actually crosses.
    # Testing the column alone left the two branches below drawing from the
    # segment all the way to a caret elsewhere in the file -- a guide on one
    # line reaching down to the caret dozens of lines later.
    if not (cursor_rect.left() <= x <= cursor_rect.right()
            and cursor_rect.top() <= y_bottom and y_top <= cursor_rect.bottom()):
        painter.drawLine(x, y_top, x, y_bottom)
        return
    if y_top < cursor_rect.top():
        painter.drawLine(x, y_top, x, cursor_rect.top())
    if cursor_rect.bottom() < y_bottom:
        painter.drawLine(x, cursor_rect.bottom(), x, y_bottom)


_OPEN_TO_CLOSE = {"(": ")", "[": "]", "{": "}"}
_CLOSE_TO_OPEN = {v: k for k, v in _OPEN_TO_CLOSE.items()}


def _code_brackets(text: str):
    """Yield `(index, char)` for every bracket in `text` outside strings and
    comments. An unterminated string or `/*` runs to the end of `text`."""
    i, n = 0, len(text)
    while i < n:
        c = text[i]
        if c == "/" and i + 1 < n:
            if text[i + 1] == "/":
                end = text.find("\n", i + 2)
                if end == -1:
                    return
                i = end + 1
                continue
            if text[i + 1] == "*":
                end = text.find("*/", i + 2)
                if end == -1:
                    return
                i = end + 2
                continue
        if c == '"':
            i += 1
            while i < n:
                if text[i] == "\\":
                    i += 2
                    continue
                if text[i] == '"':
                    i += 1
                    break
                i += 1
            continue
        if c in _OPEN_TO_CLOSE or c in _CLOSE_TO_OPEN:
            yield i, c
        i += 1


def unmatched_open_brackets(text: str) -> int:
    """How many `(`, `[` or `{` in `text` are still open at its end.

    Drives the Return auto-indent, which indents by ONE level whenever this
    is non-zero: a line that leaves a bracket open is a line the next one
    belongs inside. The exact count is kept rather than a bool because it
    costs nothing and says more when reading a failure.

    A closer with nothing to match on THIS line is ignored rather than
    counted negative, because it belongs to some earlier line. That is what
    makes `} else {` indent (the `}` closes the previous block, the `{`
    opens a new one) while `});` does not.

    Brackets inside strings and comments do not count.

    ponytail: line-local, so a `/*` opened on an earlier line is not known
    about here and brackets inside it would still count. Tracking that
    needs the highlighter's block state; not worth it until someone hits it.
    """
    stack: list[str] = []
    for _, c in _code_brackets(text):
        if c in _OPEN_TO_CLOSE:
            stack.append(c)
        elif stack and stack[-1] == _CLOSE_TO_OPEN[c]:
            stack.pop()
        # else: closes something from an earlier line -- ignore it
    return len(stack)


def opener_indent(text: str, closer: str) -> str | None:
    """The leading whitespace of the line holding the bracket that `closer`,
    typed at the end of `text`, would close -- or None when the innermost
    open bracket is not its partner (nothing open, or `]` under a `(`).

    What a closer typed on a blank line is aligned to (#767): the line that
    OPENED the block, not one step back from the line above, which lands a
    level too deep after a chained child such as `rotate(...)` / `cube(...)`.
    """
    stack: list[int] = []
    opens: list[str] = []
    for i, c in _code_brackets(text):
        if c in _OPEN_TO_CLOSE:
            stack.append(i)
            opens.append(c)
        elif opens and opens[-1] == _CLOSE_TO_OPEN[c]:
            stack.pop()
            opens.pop()
    if not opens or opens[-1] != _CLOSE_TO_OPEN[closer]:
        return None
    line = text[text.rfind("\n", 0, stack[-1]) + 1:]
    return line[:len(line) - len(line.lstrip(" \t"))]


def pair_brackets(brackets):
    """Split `(key, pos, char)` brackets into matched pairs and unmatched.

    Returns the list of unmatched `(key, pos)`, in no particular order.
    `key` is opaque -- the document scan passes a line number.

    Three ways a closer fails, and all three end up red:

    - nothing open to close (a stray `}`)
    - the wrong kind is on top AND its own partner is open below: the two
      spans CROSS rather than nest, as in `( [ { ] ) }`. There is no honest
      way to say which open bracket it "should" have closed, so everything
      still open is flagged with it and the stack is cleared -- which is why
      all six of that example are marked rather than `{`/`}` pairing up
      around the wreckage. A well-formed section after the damage matches
      normally again.
    - it is never reached, i.e. an opener is still open at the end

    Splitting this out of the document walk is what lets it be tested
    without building a QSyntaxHighlighter.
    """
    stack, bad = [], []
    for key, pos, ch in brackets:
        if ch in _OPEN_TO_CLOSE:
            stack.append((key, pos, ch))
        elif stack and stack[-1][2] == _CLOSE_TO_OPEN.get(ch):
            stack.pop()
        elif not stack:
            bad.append((key, pos))
        else:
            bad.append((key, pos))
            bad.extend((k, p) for k, p, _ in stack)
            stack.clear()
    return bad + [(k, p) for k, p, _ in stack]


class _IndentGuides(QWidget):
    """Transparent overlay that draws faint vertical lines at each indent level."""

    def __init__(self, editor: 'CodeEditor'):
        super().__init__(editor.viewport())
        self._editor = editor
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setGeometry(editor.viewport().rect())
        self.raise_()
        editor.document().contentsChanged.connect(self.update)
        # The pen colour is read fresh each paint, so a repaint is all a
        # light/dark switch needs.
        on_appearance_change(self, self.update)

    def update_geometry(self):
        self.setGeometry(self._editor.viewport().rect())
        self.raise_()
        self.update()

    def paintEvent(self, event):
        editor = self._editor
        indent_size = editor._indent_size
        if indent_size < 1:
            return

        doc_cursor = QTextCursor(editor.document())
        doc_cursor.movePosition(QTextCursor.MoveOperation.Start)
        x0 = editor.cursorRect(doc_cursor).x()
        char_w = QFontMetricsF(editor.font()).horizontalAdvance('0')

        block = editor.firstVisibleBlock()
        geom = editor.blockBoundingGeometry(block).translated(editor.contentOffset())
        top = geom.top()

        painter = QPainter(self)
        painter.setPen(QColor(guide_colors()[0]))
        cursor_rect = editor.cursorRect()

        r_top = event.rect().top()
        r_bottom = event.rect().bottom()
        r_left = event.rect().left()
        r_right = event.rect().right()

        while block.isValid() and top <= r_bottom:
            height = editor.blockBoundingRect(block).height()
            bot = top + height

            if bot >= r_top and block.isVisible():
                text = block.text()
                # Leading whitespace in columns: a tab reaches the next stop.
                n = len(text[:len(text) - len(text.lstrip(' \t'))].expandtabs(indent_size))
                # Only draw on non-empty indented lines; guides at each indent
                # column strictly inside the indentation (not at the first
                # non-whitespace column itself).
                if text.strip() and n >= indent_size:
                    col = indent_size
                    while col < n:
                        x = round(x0 + col * char_w)
                        if r_left <= x <= r_right + 1:
                            _draw_vline_avoiding_cursor(painter, x, top, bot - 1, cursor_rect)
                        col += indent_size

            block = block.next()
            if not block.isValid():
                break
            top = bot

        painter.end()


def _blocks(doc):
    """Every QTextBlock in `doc`, in order."""
    block = doc.begin()
    while block.isValid():
        yield block
        block = block.next()


class _ColumnGuide(QWidget):
    """Transparent overlay on the viewport that draws the column guides."""

    def __init__(self, editor: 'CodeEditor'):
        super().__init__(editor.viewport())
        self._editor = editor
        self._columns: list[int] = [80]
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.setAttribute(Qt.WidgetAttribute.WA_TranslucentBackground)
        self.setGeometry(editor.viewport().rect())
        self.raise_()
        on_appearance_change(self, self.update)

    def update_geometry(self):
        self.setGeometry(self._editor.viewport().rect())
        self.raise_()
        self.update()

    def set_columns(self, columns: list[int]):
        self._columns = list(columns)
        self.update()

    def paintEvent(self, event):
        if not self._columns:
            return
        cursor = QTextCursor(self._editor.document())
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        x0 = self._editor.cursorRect(cursor).x()
        metrics = QFontMetricsF(self._editor.font())
        xs = [round(x0 + metrics.horizontalAdvance("0" * c)) for c in self._columns]
        xs = [x for x in xs if event.rect().left() <= x <= event.rect().right() + 1]
        if not xs:
            return
        painter = QPainter(self)
        painter.setPen(QColor(guide_colors()[1]))
        for x in xs:
            _draw_vline_avoiding_cursor(painter, x, event.rect().top(),
                                        event.rect().bottom(),
                                        self._editor.cursorRect())
        painter.end()


class LineNumberArea(QWidget):
    def __init__(self, editor):
        super().__init__(editor)
        self._editor = editor

    def sizeHint(self):
        return QSize(self._editor.line_number_area_width(), 0)

    def paintEvent(self, event):
        self._editor.line_number_area_paint_event(event)

    def block_at_y(self, y: int):
        """The visible block at gutter height `y`, or None below the text."""
        ed = self._editor
        block = ed.firstVisibleBlock()
        top = round(ed.blockBoundingGeometry(block).translated(ed.contentOffset()).top())
        while block.isValid():
            if block.isVisible():
                h = round(ed.blockBoundingRect(block).height())
                if top <= y < top + h:
                    return block
                top += h
            block = block.next()
        return None

    def mousePressEvent(self, event):
        # Left button only: a right-click opens the context menu, and must
        # not also toggle the breakpoint or fold it lands on.
        if event.button() != Qt.MouseButton.LeftButton:
            return
        x = event.position().x()
        fold_x = self.width() - 14
        ed = self._editor
        if x >= fold_x:
            block = self.block_at_y(int(event.position().y()))
            if block:
                ed.toggle_fold(block.blockNumber())
        elif x < 14:
            block = self.block_at_y(int(event.position().y()))
            if block:
                ed.toggle_breakpoint(block.blockNumber())

    def context_menu(self, y: int):
        """The gutter's right-click menu for the line at height `y`, or None
        below the last line. Built separately from contextMenuEvent so it can
        be inspected without opening a popup."""
        block = self.block_at_y(y)
        if block is None:
            return None
        line = block.blockNumber()
        menu = QMenu(self)
        marked = line in self._editor.bookmark_lines()
        menu.addAction("Remove Bookmark" if marked else "Add Bookmark",
                       lambda: self._editor.toggle_bookmark(line))
        return menu

    def contextMenuEvent(self, event):
        menu = self.context_menu(int(event.pos().y()))
        if menu is not None:
            menu.exec(event.globalPos())


class ViewGroup(list):
    """Every view of one file, the primary first (View > Split, #506).

    Each view is its own CodeEditor on its own copy of the text (FileTab
    keeps the copies equal), so folds, wrapping and scrolling are per view.
    What is about the FILE rather than the view is kept the same in all of
    them: highlights (see _SHARED_HIGHLIGHTS), breakpoints and bookmarks,
    read-only, debug values and completion names. `active` is the view last
    focused, the one that moves its caret when something is shown."""

    def __init__(self, views):
        super().__init__(views)
        self.active = views[0]
        self.sharing = False


#: Highlights that belong to the file, so every view shows them. The
#: current-line band and bracket match follow each view's own caret.
_SHARED_HIGHLIGHTS = ("_coverage_selections", "_error_selections", "_selection_extra",
                      "_find_selections", "_exec_selection")


class _LineMarks:
    """Marked lines that stay on their text: a cursor anchored at each, so
    a mark moves as lines are added or removed above it, and deleting a
    marked line folds its mark into the neighbour. Bookmarks and
    breakpoints are both these.

    A whole-document replace (setPlainText, a select-all insert) would
    collapse every cursor to the top, so the lines as of the last edit are
    kept too, and re-anchored on. setPlainText arrives as two changes --
    everything removed, then the new text -- so that waits until there is
    text to anchor in."""

    def __init__(self, document):
        self._doc = document
        self._cursors: list[QTextCursor] = []
        self._lines: list[int] = []
        self._pending = False

    def lines(self) -> list[int]:
        """0-indexed block numbers, ascending."""
        return sorted({c.blockNumber() for c in self._cursors})

    def set_lines(self, lines):
        """Mark exactly `lines` (0-indexed), as another view of the file has them."""
        self._cursors = [QTextCursor(self._doc.findBlockByNumber(n)) for n in lines]
        self._lines = self.lines()

    def toggle(self, line: int):
        kept = [c for c in self._cursors if c.blockNumber() != line]
        if len(kept) == len(self._cursors):
            kept.append(QTextCursor(self._doc.findBlockByNumber(line)))
        self._cursors = kept
        self._lines = self.lines()

    def document_changed(self, whole: bool) -> bool:
        """Follow an edit. True if the marked lines changed."""
        if not self._cursors:
            return False
        if whole:
            self._pending = True
        if self._pending:
            if self._doc.characterCount() <= 1:
                return False
            last = self._doc.blockCount() - 1
            self._cursors = [QTextCursor(self._doc.findBlockByNumber(min(n, last))) for n in self._lines]
            self._pending = False
        before, self._lines = self._lines, self.lines()
        return self._lines != before


_OPENERS = "([{"
_CLOSERS = ")]}"
#: What auto-closing pairs (Preferences ▸ Editor, off by default; #830).
_AUTO_PAIRS = {"(": ")", "[": "]", "{": "}", '"': '"'}


def _scan_string(text, i):
    """From just past an opening quote, find where the string ends.

    Returns ``(index just past it, still open at end of line)``.

    Still open only when the line ends on a backslash, which escapes the
    newline and continues the string on the next line -- a real feature of
    the language, and the value carries no break where the source has one.
    A string simply left unclosed ends at the line end instead: the parser
    would take it further, but painting the rest of the file as one string
    over a stray quote is worse than stopping.
    """
    n = len(text)
    j = i
    while j < n:
        if text[j] == "\\":
            if j + 1 >= n:
                return n, True      # the backslash escapes the newline
            j += 2                  # \" and \\ do not end the string
            continue
        if text[j] == '"':
            return j + 1, False
        j += 1
    return n, False


def _scan_line(text, in_comment, in_string):
    """One left-to-right pass over a line for comments, strings and brackets.

    Returns ``(comment_spans, string_spans, brackets, in_comment_out,
    in_string_out)``, where spans are ``(start, length)`` and brackets are
    ``(pos, char)``. The two flags carry into the next line.

    Brackets inside a comment or a string are text, not nesting, and a
    regex pass over the line alone cannot know that -- a ``{`` in a
    ``/* ... */`` that opened three lines up, or in a string continued from
    the line above, must not shift the colours. Both the per-line colouring
    and the whole-document unmatched scan read brackets through here, so
    they cannot disagree about which ones count.

    Strings are reported as spans rather than matched by a regex for the
    same reason: ``"[^"]*"`` cannot cross a line, and stops early on an
    escaped quote.
    """
    spans, strings, brackets = [], [], []
    i, n = 0, len(text)
    if in_string:
        i, in_string = _scan_string(text, 0)
        strings.append((0, i))
    while i < n:
        if in_comment:
            end = text.find("*/", i)
            stop = n if end < 0 else end + 2
            spans.append((i, stop - i))
            in_comment = end < 0
            i = stop
            continue
        ch = text[i]
        if ch == "/" and i + 1 < n and text[i + 1] == "/":
            spans.append((i, n - i))
            break
        if ch == "/" and i + 1 < n and text[i + 1] == "*":
            spans.append((i, 2))
            in_comment = True
            i += 2
            continue
        if ch == '"':
            end, in_string = _scan_string(text, i + 1)
            strings.append((i, end - i))
            i = end
            continue
        if ch in _OPENERS or ch in _CLOSERS:
            brackets.append((i, ch))
        i += 1
    return spans, strings, brackets, in_comment, in_string


class OpenSCADHighlighter(QSyntaxHighlighter):
    def __init__(self, document):
        super().__init__(document)
        self._rules = []
        # Block number -> column of each opener that is never closed. Filled
        # by _rescan_unmatched(), read back per line in highlightBlock().
        self._unmatched = {}
        self._rescanning = False

        self._keyword_format = keyword_format = QTextCharFormat()
        keyword_format.setFontWeight(QFont.Weight.Bold)
        keywords = [
            "module", "function", "if", "else", "for", "let",
            "each", "true", "false", "undef",
        ]
        for kw in keywords:
            self._rules.append((
                QRegularExpression(rf"\b{kw}\b"),
                keyword_format,
            ))
        # Keywords only before a `<`, as the parser reads them (#1138);
        # elsewhere `include`/`use` are ordinary names.
        self._rules.append((
            QRegularExpression(r"\b(?:include|use)\b(?=\s*<)"),
            keyword_format,
        ))

        self._builtin_format = builtin_format = QTextCharFormat()
        builtins = [
            "cube", "sphere", "cylinder", "polyhedron",
            "translate", "rotate", "scale", "mirror", "multmatrix",
            "color", "hull", "minkowski", "resize", "offset",
            "union", "difference", "intersection",
            "echo", "assert", "children",
        ]
        for b in builtins:
            self._rules.append((
                QRegularExpression(rf"\b{b}\b"),
                builtin_format,
            ))

        self._number_format = number_format = QTextCharFormat()
        self._rules.append((
            QRegularExpression(r"\b\d+\.?\d*\b"),
            number_format,
        ))

        # Painted from _scan_line's spans, not a regex rule: a string can be
        # continued onto the next line with a backslash, which no per-line
        # pattern can follow, and `"[^"]*"` also stopped at the first
        # escaped quote inside one.
        self._string_format = QTextCharFormat()

        self._comment_format = QTextCharFormat()
        self._rules.append((
            QRegularExpression(r"//[^\n]*"),
            self._comment_format,
        ))
        self._block_comment_start = QRegularExpression(r"/\*")
        self._block_comment_end = QRegularExpression(r"\*/")

        self._special_var_format = QTextCharFormat()
        self._rules.append((
            QRegularExpression(r"\$\w+"),
            self._special_var_format,
        ))

        # Bracket pairs, coloured by nesting depth so a matching pair shares
        # a colour.
        #
        # Each depth bounces to the far side of the spectrum rather than
        # walking along it, by stepping two places at a time round the five
        # hues sorted by angle.
        #
        # The hues also stay clear of the red an unmatched bracket is drawn
        # in (below), so a depth colour can never be mistaken for an error.
        # There is deliberately nothing in the magenta/pink band at all:
        # the rose and orchid that used to sit there measured 30 and 50
        # degrees off red, but hue angle is the wrong test -- a saturated
        # pink reads as hot and red-adjacent however far round the wheel
        # it technically is. Every colour but the goldenrod is now at
        # least 95 degrees away, and goldenrod is dark and yellow-side
        # enough that it has never been the one confused.
        #
        # Vacating a third of the wheel is what stops the ring being an
        # even 72 degrees apart, so adjacent depths are 108 to 163 degrees
        # apart rather than a uniform 144. The tightest pair anywhere in
        # the set is 53 degrees, between two colours that are never
        # adjacent in depth.
        #
        # Saturation and value are tuned per colour for readability. Hue is
        # not free: it carries both the spacing and the distance from red.
        # Five depths: dark goldenrod 42, spring green 150, pastel violet
        # 258, green 95, blue 205. The angles are the point; the light theme
        # keeps them and only lowers lightness (ui_colors.syntax_colors).
        self._bracket_formats = [QTextCharFormat() for _ in range(5)]

        # An opener with no closer is an error, not a depth. Bold as well as
        # red: rose sits in the depth cycle, and colour alone would leave the
        # two telling apart by hue on a dark background.
        self._unmatched_format = QTextCharFormat()
        self._unmatched_format.setFontWeight(QFont.Weight.Bold)

        # Every colour above comes from here, and comes back through here on
        # a light/dark switch -- the formats are shared by reference with the
        # rules built in this constructor, so recolouring them in place and
        # rehighlighting is all a retheme needs.
        self._apply_syntax_colors()
        on_appearance_change(self, self._retheme_syntax)

        document.contentsChanged.connect(self._rescan_unmatched)

    def _apply_syntax_colors(self):
        """Paint the current theme's palette onto the shared formats."""
        c = syntax_colors()
        self._keyword_format.setForeground(QColor(c["keyword"]))
        self._builtin_format.setForeground(QColor(c["builtin"]))
        self._number_format.setForeground(QColor(c["number"]))
        self._string_format.setForeground(QColor(c["string"]))
        self._comment_format.setForeground(QColor(c["comment"]))
        self._special_var_format.setForeground(QColor(c["special_var"]))
        for fmt, colour in zip(self._bracket_formats, c["brackets"]):
            fmt.setForeground(QColor(colour))
        self._unmatched_format.setForeground(QColor(c["unmatched"]))

    def _retheme_syntax(self):
        self._apply_syntax_colors()
        self.rehighlight()

    _OPENERS = _OPENERS
    _CLOSERS = _CLOSERS

    def _rescan_unmatched(self):
        """Find every bracket the document never properly pairs.

        Whether an opener is unmatched is not a property of its own line --
        the closer can be thousands of lines below -- so this walks the
        whole document, on every edit.

        Measured at 15ms on the largest BOSL2 file (skin.scad, 5400 lines),
        which is what buys running it outright rather than debounced: a
        delayed scan leaves the red on a stale line number for as long as
        it waits, so typing above an unclosed bracket would drag the mark
        down the screen a beat behind the cursor.

        ponytail: re-reads every line each time. Cache per-block bracket
        lists and re-scan only edited blocks if a file ever makes this
        felt -- 15ms is inside a frame, and real .scad files are far
        smaller than BOSL2's largest.
        """
        if self._rescanning:  # our own rehighlightBlock() calls come back here
            return
        doc = self.document()
        all_brackets, in_comment, in_string = [], False, False
        block = doc.firstBlock()
        while block.isValid():
            _, _, brackets, in_comment, in_string = _scan_line(
                block.text(), in_comment, in_string)
            number = block.blockNumber()
            for pos, ch in brackets:
                all_brackets.append((number, pos, ch))
            block = block.next()

        # Openers never closed, closers that close nothing, and both sides
        # of a crossing all come back together -- an unmatched bracket is an
        # unmatched bracket whichever way it points.
        unmatched = {}
        for number, pos in pair_brackets(all_brackets):
            unmatched.setdefault(number, set()).add(pos)
        stale = [n for n in set(unmatched) | set(self._unmatched)
                 if unmatched.get(n) != self._unmatched.get(n)]
        if not stale:
            return
        self._unmatched = unmatched

        # Only the lines whose verdict actually changed, so an edit deep in
        # a large file does not repaint the whole document.
        self._rescanning = True
        try:
            for number in stale:
                block = doc.findBlockByNumber(number)
                if block.isValid():
                    self.rehighlightBlock(block)
        finally:
            self._rescanning = False

    def highlightBlock(self, text):
        for pattern, fmt in self._rules:
            it = pattern.globalMatch(text)
            while it.hasNext():
                match = it.next()
                self.setFormat(match.capturedStart(), match.capturedLength(), fmt)

        # The block state carries three things across lines: depth in the
        # high bits, "inside a string continued from the line above" in bit
        # 1, "inside a block comment" in bit 0. -1 is Qt's "no previous
        # state" for the first block.
        prev = self.previousBlockState()
        in_comment = prev >= 0 and bool(prev & 1)
        in_string = prev >= 0 and bool(prev & 2)
        depth = (prev >> 2) if prev >= 0 else 0

        spans, strings, brackets, in_comment, in_string = _scan_line(
            text, in_comment, in_string)
        for start, length in spans:
            self.setFormat(start, length, self._comment_format)
        # After the regex rules, so a keyword inside a string does not keep
        # its keyword colour.
        for start, length in strings:
            self.setFormat(start, length, self._string_format)

        unmatched = self._unmatched.get(self.currentBlock().blockNumber(), ())
        for pos, ch in brackets:
            if ch in _OPENERS:
                # An unmatched opener still counts towards the depth, so the
                # brackets that DO pair below it keep the colours they had.
                self.setFormat(pos, 1, self._unmatched_format if pos in unmatched
                               else self._bracket_formats[depth % len(self._bracket_formats)])
                depth += 1
            else:
                # Clamped: a stray closer would otherwise drive the depth
                # negative and recolour everything after it.
                depth = max(0, depth - 1)
                # Same test as the opener branch. Without it the scan would
                # correctly identify an unmatched closer and then paint it
                # the ordinary depth colour anyway, which is exactly how a
                # stray `}` stayed un-red.
                self.setFormat(pos, 1, self._unmatched_format if pos in unmatched
                               else self._bracket_formats[depth % len(self._bracket_formats)])

        self.setCurrentBlockState(
            (depth << 2) | (2 if in_string else 0) | (1 if in_comment else 0))


class FindBar(QWidget):
    """Floating find/replace overlay, parented to CodeEditor."""

    def __init__(self, editor: 'CodeEditor'):
        super().__init__(editor)
        self._editor = editor
        self._matches: list[QTextCursor] = []
        self._current: int = -1
        #: Where _go_to_current parked the caret, so a later step can tell
        #: "still where I left it" from "the user has moved on". None until
        #: something has been stepped to.
        self._caret_after_step: int | None = None
        self._setup_ui()
        self.hide()

    def _apply_theme(self):
        """Repaint for the current light/dark palette.

        The bar fills its own background (it floats over the code), so the
        colour cannot be left to inherit -- but it must still follow the
        theme. This was hardcoded to a light grey, which left the palette's
        white text sitting on an off-white bar in dark mode.
        """
        from PySide6.QtGui import QPalette
        pal = self.palette()
        pal.setColor(QPalette.ColorRole.Window, QColor(find_bar_bg()))
        self.setPalette(pal)
        self._style_toggles()
        # A search may already be showing results when the theme flips.
        if self._matches:
            self._update_highlights()

    def _setup_ui(self):
        self.setAutoFillBackground(True)
        self._apply_theme()
        # The bar outlives any single appearance change, so track later ones
        # rather than only painting once at construction.
        on_appearance_change(self, self._apply_theme)

        outer = QVBoxLayout(self)
        outer.setContentsMargins(6, 4, 6, 4)
        outer.setSpacing(3)

        # --- Find row ---
        find_row = QHBoxLayout()
        find_row.setSpacing(2)

        # Disclosure triangle: collapsed shows Find alone, expanded reveals
        # the Replace row. Sits left of the field, where the thing it
        # expands begins.
        self._btn_disclose = QPushButton("▶")
        self._btn_disclose.setCheckable(True)
        self._btn_disclose.setFlat(True)
        self._btn_disclose.setFixedSize(self._DISCLOSE_W, 22)
        self._btn_disclose.setToolTip("Show Replace")
        # A checkable button paints a pressed-looking background when
        # checked. The arrow already turns from > to v, which says the same
        # thing without the dark slab. The other toggles keep theirs -- for
        # them the fill IS the state readout, since their labels never
        # change.
        self._btn_disclose.setStyleSheet(
            "QPushButton { border: none; background: transparent; }")
        find_row.addWidget(self._btn_disclose)

        self._find_input = QLineEdit()
        self._find_input.setPlaceholderText("Find")
        # 48, not 160: the toggles are fixed-size now, so the fields are the
        # only widgets that can give. A 160 floor made the row wider than a
        # narrow editor could hold, and the layout ran the buttons over the
        # field instead. It still gets every pixel that is spare, since a
        # QLineEdit expands by default.
        self._find_input.setMinimumWidth(48)
        find_row.addWidget(self._find_input)

        self._match_label = QLabel()
        # No reserved width. At 58 it held that gap open between the field
        # and the buttons even with nothing to say, which was most of the
        # time. The field expands, so it absorbs the label growing and
        # shrinking -- the buttons stay put either way.
        self._match_label.setMinimumWidth(0)
        self._match_label.setAlignment(Qt.AlignmentFlag.AlignCenter)

        self._btn_prev = QPushButton("◀")
        self._btn_next = QPushButton("▶")
        self._btn_case = QPushButton("Aa")
        self._btn_case.setCheckable(True)
        self._btn_case.setToolTip("Match Case")
        self._btn_word = QPushButton()
        self._btn_word.setCheckable(True)
        self._btn_word.setToolTip("Match Whole Word")
        self._refresh_word_icon()
        self._btn_regex = QPushButton(".*")
        self._btn_regex.setCheckable(True)
        self._btn_regex.setToolTip("Use Regular Expression")
        self._btn_close = QPushButton("✕")
        self._btn_close.setToolTip("Close (Escape)")

        # Width from the label, not a flat 22: "Aa" and ".*" are two glyphs
        # and were being clipped at that size, while the single-glyph arrows
        # fit fine. Height stays fixed so the row keeps one baseline.
        fm = self.fontMetrics()
        for btn in (self._btn_case, self._btn_word, self._btn_regex,
                    self._btn_prev, self._btn_next, self._btn_close):
            btn.setFixedSize(max(22, fm.horizontalAdvance(btn.text()) + 12), 22)
            btn.setFlat(True)
        # Toggles first, then the arrows, then the count, then close: the
        # arrows act on the search rather than configuring it, and the count
        # reads as what they just did rather than as part of the field.
        for w in (self._btn_case, self._btn_word, self._btn_regex,
                  self._btn_prev, self._btn_next, self._match_label,
                  self._btn_close):
            find_row.addWidget(w)
        self._style_toggles()

        outer.addLayout(find_row)

        # --- Replace row (hidden in find-only mode) ---
        self._replace_widget = QWidget()
        replace_row = QHBoxLayout(self._replace_widget)
        replace_row.setContentsMargins(0, 0, 0, 0)
        replace_row.setSpacing(2)
        # Indent past where the disclosure triangle sits in the row above,
        # so the two fields share a left edge instead of stepping.
        replace_row.addSpacing(self._DISCLOSE_W + replace_row.spacing())

        self._replace_input = QLineEdit()
        self._replace_input.setPlaceholderText("Replace")
        self._replace_input.setMinimumWidth(48)
        replace_row.addWidget(self._replace_input)

        # Icons, not text: "Replace" and "Replace All" are wide enough that
        # a narrow editor squeezed them until the labels were cut mid-word
        # ("eplace Al"). A fixed-size icon button cannot be squeezed, so the
        # row stops depending on how much width is left over.
        self._btn_replace = QPushButton()
        self._btn_replace.setToolTip("Replace")
        self._btn_replace_all = QPushButton()
        self._btn_replace_all.setToolTip("Replace All")
        for btn in (self._btn_replace, self._btn_replace_all):
            btn.setFlat(True)
            btn.setFixedSize(24, 22)
        self._refresh_replace_icons()
        replace_row.addWidget(self._btn_replace)
        replace_row.addWidget(self._btn_replace_all)
        replace_row.addStretch()

        outer.addWidget(self._replace_widget)
        self._replace_widget.hide()

        # Connections. The _on_search_changed ones are WRAPPED because
        # textChanged passes the new text and toggled passes a bool, and it
        # takes no argument.
        self._find_input.textChanged.connect(lambda _text: self._on_search_changed())
        self._btn_case.toggled.connect(lambda _on: self._on_search_changed())
        self._btn_disclose.toggled.connect(self._on_disclose_toggled)
        self._btn_word.toggled.connect(lambda _on: self._on_search_changed())
        self._btn_regex.toggled.connect(lambda _on: self._on_search_changed())
        self._btn_prev.clicked.connect(self._find_prev)
        self._btn_next.clicked.connect(self._find_next)
        self._btn_close.clicked.connect(self.close_bar)
        self._btn_replace.clicked.connect(self._replace_one)
        self._btn_replace_all.clicked.connect(self._replace_all)

        self._editor.document().contentsChanged.connect(self._on_doc_changed)
        # See eventFilter: Enter has to be handled in one place only.
        self._find_input.installEventFilter(self)

    # ------------------------------------------------------------------
    # Show / hide
    # ------------------------------------------------------------------

    # 16x16 viewBox. {c} is substituted with the palette's button-text
    # colour -- an SVG has no way to inherit it, and a fixed hex would
    # vanish against a dark background.
    _SVG_REPLACE = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
        '<path d="M2 3.5 H8.5 a3 3 0 0 1 3 3 V8.2" fill="none" stroke="{c}"'
        ' stroke-width="1.3" stroke-linecap="round"/>'
        '<path d="M9.6 6.9 L11.5 8.9 L13.4 6.9" fill="none" stroke="{c}"'
        ' stroke-width="1.3" stroke-linecap="round" stroke-linejoin="round"/>'
        '<rect x="8.3" y="9.6" width="6.4" height="4.2" rx="1"'
        ' fill="none" stroke="{c}" stroke-width="1.3"/>'
        '</svg>'
    )
    # Same arrow, two stacked targets -- "all of them" rather than one.
    _SVG_REPLACE_ALL = (
        '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 16 16">'
        '<path d="M1.6 2.6 H8 a3 3 0 0 1 3 3 V6.6" fill="none" stroke="{c}"'
        ' stroke-width="1.2" stroke-linecap="round"/>'
        '<path d="M9.3 5.5 L11 7.2 L12.7 5.5" fill="none" stroke="{c}"'
        ' stroke-width="1.2" stroke-linecap="round" stroke-linejoin="round"/>'
        '<rect x="5.4" y="7.9" width="6.0" height="3.1" rx="0.8"'
        ' fill="none" stroke="{c}" stroke-width="1.2"/>'
        '<rect x="8.4" y="11.0" width="6.0" height="3.1" rx="0.8"'
        ' fill="none" stroke="{c}" stroke-width="1.2"/>'
        '</svg>'
    )

    def _svg_icon(self, svg: str, w: int, h: int) -> QIcon:
        from PySide6.QtSvg import QSvgRenderer
        dpr = self.devicePixelRatioF() or 1.0
        pm = QPixmap(int(w * dpr), int(h * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        QSvgRenderer(svg.format(c=self.palette().buttonText().color().name()).encode()).render(painter)
        painter.end()
        return QIcon(pm)

    def _refresh_replace_icons(self):
        for btn, svg in ((self._btn_replace, self._SVG_REPLACE),
                          (self._btn_replace_all, self._SVG_REPLACE_ALL)):
            btn.setIcon(self._svg_icon(svg, 16, 16))
            btn.setIconSize(QSize(16, 16))

    # Width of the disclosure triangle. The replace row indents by this
    # plus one spacing so its field lines up with the find field.
    _DISCLOSE_W = 18

    def _style_toggles(self):
        """Draw the option toggles' on/off states ourselves (#545).

        Left to the platform, a flat checkable button on Windows draws its
        checked label in the on-accent colour -- white -- but a flat button
        gets no accent fill, so "Aa" and ".*" turned white on the light bar
        exactly when they were ON: the one state that changes what a search
        finds, invisible. Off is plain button text; on is the theme's
        highlight fill with its own text colour, a pair every theme already
        makes legible. Rerun on every theme change, since the colours are
        read now rather than tracked.
        """
        if not hasattr(self, "_btn_case"):
            return                      # _apply_theme runs before _setup_ui builds them
        pal = self.palette()
        text = pal.buttonText().color().name()
        on_bg = pal.highlight().color().name()
        on_text = pal.highlightedText().color().name()
        sheet = (f"QPushButton {{ border: none; border-radius: 3px; background: transparent;"
                 f" color: {text}; }}"
                 f"QPushButton:hover {{ background: rgba(128, 128, 128, 0.25); }}"
                 f"QPushButton:checked {{ background: {on_bg}; color: {on_text}; }}")
        for btn in (self._btn_case, self._btn_word, self._btn_regex):
            btn.setStyleSheet(sheet)
        self._refresh_word_icon()

    def _refresh_word_icon(self):
        """Paint the Match Whole Word icon: 'ab' with a rule beneath it.

        Drawn rather than set as underlined text -- macOS's native button
        style renders the label through the system and drops the font's
        underline attribute, so a QFont with setUnderline(True) reads as
        plain 'ab'. Checking font().underline() only confirms the property
        was stored, not that anything appears.
        """
        w, h = 18, 14
        icon = QIcon()
        # Two pixmaps: off in button text, on in the highlighted-text colour
        # that sits on the checked fill (see _style_toggles).
        for color, state in ((self.palette().buttonText().color(), QIcon.State.Off),
                             (self.palette().highlightedText().color(), QIcon.State.On)):
            icon.addPixmap(self._word_pixmap(w, h, color), QIcon.Mode.Normal, state)
        self._btn_word.setIcon(icon)
        self._btn_word.setIconSize(QSize(w, h))

    def _word_pixmap(self, w: int, h: int, color) -> QPixmap:
        dpr = self.devicePixelRatioF() or 1.0
        pm = QPixmap(int(w * dpr), int(h * dpr))
        pm.setDevicePixelRatio(dpr)
        pm.fill(Qt.GlobalColor.transparent)

        font = QFont(self.font())
        font.setPointSizeF(max(8.0, self.font().pointSizeF() - 1))

        painter = QPainter(pm)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setRenderHint(QPainter.RenderHint.TextAntialiasing)
        painter.setFont(font)
        painter.setPen(color)
        fm = painter.fontMetrics()
        text = "ab"
        tw = fm.horizontalAdvance(text)
        x = (w - tw) / 2
        baseline = h - 4                      # leave room for the rule below
        painter.drawText(QPoint(int(x), int(baseline)), text)
        painter.setPen(QPen(color, 1.2))
        painter.drawLine(int(x), h - 2, int(x + tw), h - 2)
        painter.end()
        return pm

    def changeEvent(self, event):
        # Repaint the icon when the palette flips (macOS light/dark), or it
        # keeps the old text colour and can end up invisible.
        super().changeEvent(event)
        if event.type() == QEvent.Type.PaletteChange and hasattr(self, "_btn_word"):
            self._style_toggles()
            self._refresh_replace_icons()

    def _on_disclose_toggled(self, expanded: bool):
        self._btn_disclose.setText("▼" if expanded else "▶")
        self._btn_disclose.setToolTip("Hide Replace" if expanded else "Show Replace")
        self._replace_widget.setVisible(expanded)
        # The bar changes height, so it has to be re-measured and re-placed
        # or it overlaps the text or leaves a gap.
        self.adjustSize()
        self._editor._reposition_find_bar()

    def open_find(self):
        self._btn_disclose.setChecked(False)
        self._replace_widget.hide()
        self._show_and_focus()

    def open_replace(self):
        # setChecked drives _on_disclose_toggled, which does the showing --
        # one path, so the arrow can never disagree with what is visible.
        self._btn_disclose.setChecked(True)
        self._replace_widget.show()
        self._show_and_focus()

    def _show_and_focus(self):
        self.adjustSize()
        self.show()
        self._editor._reposition_find_bar()
        self._find_input.setFocus()
        self._find_input.selectAll()
        self._on_search_changed()

    def close_bar(self):
        self.hide()
        self._matches = []
        self._current = -1
        self._editor._find_selections = []
        self._editor._refresh_extra_selections()
        self._editor.setFocus()

    # ------------------------------------------------------------------
    # Key handling
    # ------------------------------------------------------------------

    def eventFilter(self, obj, event):
        """Enter in the search field steps the search, exactly once.

        QLineEdit emits returnPressed AND leaves the key event unaccepted so
        a parent can act on it too, so connecting returnPressed while
        keyPressEvent below also handled Return gave every Enter TWO steps.
        With three matches that reads as stepping backwards -- 3/3, 2/3,
        1/3 -- because two forward is one back (#417 follow-up). It also
        cancelled Shift+Enter out entirely: one step each way.

        Filtering the field itself and consuming the key leaves exactly one
        handler, whatever Qt decides to do with the event afterwards.
        """
        if (obj is self._find_input and event.type() == QEvent.Type.KeyPress
                and event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter)):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self._find_prev()
            else:
                self._find_next()
            return True
        return super().eventFilter(obj, event)

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self.close_bar()
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            if event.modifiers() & Qt.KeyboardModifier.ShiftModifier:
                self._find_prev()
            else:
                self._find_next()
            return
        super().keyPressEvent(event)

    # ------------------------------------------------------------------
    # Search logic
    # ------------------------------------------------------------------

    def _make_pattern(self) -> QRegularExpression | None:
        text = self._find_input.text()
        if not text:
            return None
        if not self._btn_regex.isChecked():
            text = QRegularExpression.escape(text)
        if self._btn_word.isChecked():
            # Non-capturing group so the \b anchors bind to the whole
            # pattern rather than to whatever the user's regex starts and
            # ends with -- \bfoo|bar\b would anchor only foo's left and
            # bar's right.
            text = rf"\b(?:{text})\b"
        opts = QRegularExpression.PatternOption(0)
        if not self._btn_case.isChecked():
            opts |= QRegularExpression.PatternOption.CaseInsensitiveOption
        pat = QRegularExpression(text, opts)
        return pat if pat.isValid() else None

    def _on_search_changed(self):
        """Recompute the match list and the highlights, moving nothing.

        Typing never moves the editor's cursor or scrolls the view --
        neither typing in the DOCUMENT (the jump used to select the match,
        so the next keystroke replaced it, and typing a word with the bar
        open silently overwrote a different occurrence per letter, #376)
        nor typing in the SEARCH field (#417: the view jumped around
        mid-word, and because each jump left the cursor at the end of the
        hit, the NEXT keystroke searched on from there -- three letters
        into a word you were three occurrences down the file).

        Leaving the cursor alone is also what makes the cursor itself the
        one honest search origin, which is what Next/Prev use.
        """
        if self.isHidden():
            return
        pattern = self._make_pattern()
        self._matches = []
        if pattern is None:
            self._match_label.setText("")
            self._find_input.setStyleSheet("")
            self._editor._find_selections = []
            self._editor._refresh_extra_selections()
            return

        doc = self._editor.document()
        # FindCaseSensitively must be passed here, not left to the pattern:
        # QTextDocument.find() forces CaseInsensitiveOption on (or off) the
        # regex to match its own flags, so _make_pattern's option was being
        # overwritten and Match Case never did anything.
        flags = QTextDocument.FindFlag.FindCaseSensitively if self._btn_case.isChecked() \
            else QTextDocument.FindFlag(0)
        # Step the scan by a position that always moves forward. Resuming
        # from the match itself puts a ZERO-WIDTH match back where it
        # started, so ``^``, ``\b``, ``a*`` or ``(?=x)`` returned the same
        # position forever and the editor froze on the first keystroke of a
        # regexp (#1200). Qt's own find-next skips an empty match the same
        # way, by one character.
        pos = 0
        while True:
            c = doc.find(pattern, pos, flags)
            if c.isNull():
                break
            self._matches.append(c)
            pos = c.selectionEnd() if c.hasSelection() else c.position() + 1

        if not self._matches:
            self._match_label.setText("No results")
            # Explicit colour, not just a background: the palette's own text
            # is white in dark mode and would vanish into the tint.
            no_bg, no_fg = find_no_match_colors()
            self._find_input.setStyleSheet(
                f"background: {no_bg}; color: {no_fg};")
            self._current = -1
            self._editor._find_selections = []
            self._editor._refresh_extra_selections()
            return

        self._find_input.setStyleSheet("")
        # Which match Enter would take you to, marked but not scrolled to.
        self._current = self._match_at_or_after(self._editor.textCursor().position())
        self._update_highlights()

    def _on_doc_changed(self):
        if self.isVisible():
            self._on_search_changed()

    def _update_highlights(self):
        sels = []
        for i, m in enumerate(self._matches):
            sel = QTextEdit.ExtraSelection()
            # Both foregrounds set explicitly. These backgrounds are pale
            # amber whatever the theme, so leaving the text to the palette
            # (as the non-current branch used to) turns it white-on-amber
            # the moment the app goes dark.
            cur_bg, cur_fg, other_bg, other_fg = find_match_colors()
            if i == self._current:
                sel.format.setBackground(QColor(cur_bg))
                sel.format.setForeground(QColor(cur_fg))
            else:
                sel.format.setBackground(QColor(other_bg))
                sel.format.setForeground(QColor(other_fg))
            sel.cursor = m
            sels.append(sel)
        self._editor._find_selections = sels
        self._editor._refresh_extra_selections()
        n = len(self._matches)
        self._match_label.setText(f"{self._current + 1}/{n}" if n else "")

    def _match_at_or_after(self, pos: int) -> int:
        """The first match starting at or after `pos`, wrapping to the top."""
        for i, m in enumerate(self._matches):
            if m.selectionStart() >= pos:
                return i
        return 0

    def _match_before(self, pos: int) -> int:
        """The last match ending strictly before `pos`, wrapping to the end.

        Strictly, so that stepping back from the caret Next just left at the
        end of a match reaches the match before it rather than that one.
        """
        for i in range(len(self._matches) - 1, -1, -1):
            if self._matches[i].selectionEnd() < pos:
                return i
        return len(self._matches) - 1

    def _go_to_current(self):
        """Scroll to the current match and leave a caret at the end of it.

        A caret, NOT the match selected (#417): a selection is invisible as
        a cursor, so the arrow keys looked dead and the next thing typed
        replaced the word that was found. The match is already obvious from
        its highlight. The caret being AFTER the match is also what makes a
        second Next move on rather than find the same one again.
        """
        if not (0 <= self._current < len(self._matches)):
            return
        c = QTextCursor(self._editor.document())
        c.setPosition(self._matches[self._current].selectionEnd())
        self._editor.setTextCursor(c)
        self._editor.center_unless_comfortable()
        self._caret_after_step = c.position()

    def _find_next(self):
        # From the CURSOR, not from the last match found (#417): scroll
        # somewhere else, click, and Next should carry on from where you
        # are, not from wherever the search had got to.
        if not self._matches:
            return
        self._current = self._step_from(forward=True)
        self._update_highlights()
        self._go_to_current()

    def _find_prev(self):
        if not self._matches:
            return
        self._current = self._step_from(forward=False)
        self._update_highlights()
        self._go_to_current()

    def _step_from(self, forward: bool) -> int:
        """The match an arrow should move to.

        Two cases, and the caret says which. If it is still where the last
        step left it, the user has not moved since, so this is a plain step
        on from the current match -- and stepping on from the last match
        wraps round to the first. If the caret is anywhere else, the user
        put it there and the search runs from it (#417).

        Stepping by index rather than by position is what guarantees an
        arrow always moves: searching from a caret the user parked at the
        start of a match finds that same match again, which reads as a dead
        button, and reads worst of all on the last match, where the step is
        meant to wrap.
        """
        n = len(self._matches)
        pos = self._editor.textCursor().position()
        if self._caret_after_step is not None and pos == self._caret_after_step \
                and 0 <= self._current < n:
            return (self._current + (1 if forward else -1)) % n
        return self._match_at_or_after(pos) if forward else self._match_before(pos)

    # ------------------------------------------------------------------
    # Replace logic
    # ------------------------------------------------------------------

    def _replace_one(self):
        if not self._matches or self._current < 0:
            return
        self._matches[self._current].insertText(self._replace_input.text())
        # _on_doc_changed will re-run the search

    def _replace_all(self):
        if not self._matches:
            return
        replacement = self._replace_input.text()
        undo_cursor = QTextCursor(self._editor.document())
        undo_cursor.beginEditBlock()
        for m in reversed(self._matches):
            m.insertText(replacement)
        undo_cursor.endEditBlock()
        # _on_doc_changed will re-run the search




def _line_segments(text, a, b):
    """Each line of `text[a:b]`, trimmed of leading and trailing whitespace,
    skipping any that is blank."""
    i = a
    while i < b:
        nl = text.find("\n", i, b)
        stop = b if nl == -1 else nl
        x, y = i, stop
        while x < y and text[x].isspace():
            x += 1
        while y > x and text[y - 1].isspace():
            y -= 1
        if y > x:
            yield x, y
        i = stop + 1

def _flatten_spans(items):
    """Disjoint runs from possibly-nested (start, end, flag) intervals, the
    innermost interval deciding each run's flag. Adjacent runs that agree
    are merged, so the common case is one selection per contiguous region
    rather than one per span.
    """
    if not items:
        return []
    bounds = sorted({p for a, b, _ in items for p in (a, b)})
    by_start = sorted(items, key=lambda t: t[0])
    runs = []
    active = []
    nxt = 0
    for p, q in zip(bounds, bounds[1:]):
        while nxt < len(by_start) and by_start[nxt][0] <= p:
            active.append(by_start[nxt])
            nxt += 1
        active = [t for t in active if t[1] > p]
        if not active:
            continue
        # Innermost: latest start, and among equal starts the tightest end.
        # AST spans nest properly, so this is the containing span.
        flag = max(active, key=lambda t: (t[0], -t[1]))[2]
        if runs and runs[-1][1] == p and runs[-1][2] == flag:
            runs[-1] = (runs[-1][0], q, flag)
        else:
            runs.append((p, q, flag))
    return runs

def _modifier_label(modifier) -> str:
    """How this platform writes a modifier on its own -- U+21E7/U+2318 on
    macOS, Shift+/Ctrl+ elsewhere. Qt renders a bare modifier as the empty
    string, so it is spelled against a real key and the key taken back off;
    asking Qt at all is what keeps Cmd-vs-Ctrl out of the code."""
    with_key = QKeySequence(modifier | Qt.Key.Key_Up).toString(
        QKeySequence.SequenceFormat.NativeText)
    arrow = QKeySequence(Qt.Key.Key_Up).toString(
        QKeySequence.SequenceFormat.NativeText)
    return with_key.removesuffix(arrow).rstrip("+")


class CodeEditor(QPlainTextEdit):
    #: See set_append_line_on_down(). Off unless a preference turns it on,
    #: so an editor built without one behaves the way the platform does.
    _append_line_on_down = False
    #: See set_auto_close().
    _auto_close = False
    #: See set_indent_with_tabs().
    _indent_with_tabs = False

    breakpoints_changed = Signal(object)       # emits set[int] of 0-indexed block numbers
    go_to_definition_requested = Signal(str)   # emits the identifier word
    # The <path> of an include/use statement, as written (#809).
    open_include_requested = Signal(str)
    edit_parameter_requested = Signal(str)     # emits a Customizer parameter's name
    print_to_console = Signal(str)             # emits formatted assignment string
    print_value_to_console = Signal(str, object)  # emits (name, value) for viewer-aware logging
    choose_color_requested = Signal(str)       # a colour literal's text, now selected
    source_edited_externally = Signal()        # emits after an "Edit as..." Save writes back to source
    value_nudged = Signal(int, int, str)       # (start, end, replacement) from an armed nudge
    value_nudge_status = Signal(str)           # status-bar text while armed, "" when not
    use_library_requested = Signal()           # emits to open the Use Library picker
    replace_with_value_requested = Signal(str, int, int)  # (name, start, end) of a computed assignment
    view_focused = Signal()                    # this view took the keyboard focus
    split_requested = Signal(object)           # a Qt.Orientation: split this view
    close_split_requested = Signal()           # close this view (a split, not the primary)

    def __init__(self, parent=None):
        super().__init__(parent)
        #: This file's views; just this one until FileTab splits it.
        self.views = ViewGroup([self])
        self._shared_refs = ()
        self._line_number_area = LineNumberArea(self)
        self._highlighter = OpenSCADHighlighter(self.document())
        on_appearance_change(self, self._retheme)
        self._keep_selection_visible()

        self.setUndoRedoEnabled(False)

        self._indent_size: int = 4
        # Closers auto-close typed, each a cursor sitting just before it, so
        # it follows edits. Only these are typed over or deleted with their
        # opener; a closer the user typed is always left alone.
        self._auto_closed: list[QTextCursor] = []

        font = QFont("Menlo", 13)
        font.setStyleHint(QFont.StyleHint.Monospace)
        self.setFont(font)
        self.setTabStopDistance(
            self.fontMetrics().horizontalAdvance(" ") * self._indent_size
        )

        self._error_selections: list = []
        # A parse-error squiggle is an ExtraSelection anchored in the
        # document: left in place, it stretches under everything typed
        # inside it (#388). Any edit drops it; the next render puts a fresh
        # one where it now belongs.
        self.document().contentsChanged.connect(self.clear_errors)
        # Coverage tints are anchored the same way and go stale the same way
        # (the spans have moved); the next coverage render restores them.
        self._coverage_selections: list = []
        self.document().contentsChanged.connect(self.clear_coverage)
        self._selection_extra: list = []
        self._nudge_span: tuple | None = None  # armed value span, see arm_value_nudge
        self._last_reflow_width: int | None = None  # session memory, see ask_reflow_width
        self._exec_selection: list = []
        self._find_selections: list = []
        self._bracket_selections: list = []
        self._current_line_selection: list = []
        self._highlight_current_line = True
        self._find_bar = FindBar(self)
        self._indent_guides = _IndentGuides(self)
        self._column_guide = _ColumnGuide(self)

        self._completer = QCompleter(self)
        self._completer.setWidget(self)
        self._completer.setCompletionMode(QCompleter.CompletionMode.PopupCompletion)
        self._completer.setCaseSensitivity(Qt.CaseSensitivity.CaseSensitive)
        self._completer_model = QStringListModel(self)
        self._completer.setModel(self._completer_model)
        self._completer.activated.connect(self._insert_completion)
        self._user_names: list[str] = []
        self._user_callables: set[str] = set()
        self._user_variables: set[str] = set()
        self._update_completer_words()

        self._debug_locals: dict | None = None
        # Bookmarks (Edit menu, Ctrl+F2 / F2 / Shift+F2) and breakpoints (the
        # gutter's left column): both stay on their text as lines are added
        # or removed above them -- see _LineMarks.
        self._bookmarks = _LineMarks(self.document())
        self._breakpoint_marks = _LineMarks(self.document())
        self._doc_chars = self.document().characterCount()
        self.document().contentsChange.connect(self._track_marks)

        self._fold_regions: dict[int, int] = {}
        self._folded: set[int] = set()
        self._fold_dirty: bool = True
        self._fold_busy: bool = False

        self.blockCountChanged.connect(self._update_line_number_area_width)
        self.updateRequest.connect(self._update_line_number_area)
        self.horizontalScrollBar().valueChanged.connect(self._reposition_scroll_overlays)
        self.verticalScrollBar().valueChanged.connect(self._reposition_scroll_overlays)
        self.document().contentsChanged.connect(self._on_doc_changed)
        self.cursorPositionChanged.connect(self._update_current_line)
        self.cursorPositionChanged.connect(self._update_bracket_match)
        self.cursorPositionChanged.connect(self._track_arg_hint)
        self.updateRequest.connect(lambda *_: self._place_arg_hint())
        self._arg_hint = None        # the label, made on first use
        self._arg_hint_open = None   # a QTextCursor on the call's '('
        self._update_line_number_area_width()

    _BP_W = 14  # breakpoint column width (left gutter)

    #: The editor never shrinks below this many characters of code. A dock
    #: or splitter will otherwise squeeze it to nothing, and the gutter and
    #: scrollbar keep their width regardless, so the TEXT is what vanishes
    #: first -- long before the pane looks small enough to have stopped
    #: being usable.
    _MIN_COLUMNS = 40

    def _apply_min_width(self):
        """Clamp the editor to `_MIN_COLUMNS` characters of code plus chrome.

        A real `setMinimumWidth`, not just a `minimumSizeHint` override: the
        hint only guides layouts, and a direct `resize()` walks straight past
        it (measured -- a squeeze to 40px stayed at 40px with the hint alone).

        Recomputed rather than baked in, so it follows a preferences font
        change or a Cmd+[/Cmd+] zoom. The gutter counts because it eats real
        width (breakpoint column, line numbers) and grows with the line
        count; the scrollbar extent counts because macOS overlay scrollbars
        still reserve it.
        """
        chars = self.fontMetrics().horizontalAdvance("0") * self._MIN_COLUMNS
        chrome = (self.line_number_area_width()
                  + self.style().pixelMetric(QStyle.PixelMetric.PM_ScrollBarExtent)
                  + 2 * self.frameWidth())
        self.setMinimumWidth(chars + chrome)

    def changeEvent(self, event):
        # A new font changes how wide 40 characters are, so the floor moves.
        if event.type() == QEvent.Type.FontChange:
            self._apply_min_width()
        super().changeEvent(event)

    #: Smallest size the zoom steps down to; the editor stays readable.
    _MIN_POINT_SIZE = 6
    #: One wheel notch, in angleDelta units (1/8 degree).
    _WHEEL_NOTCH = 120

    def step_font_size(self, step: int):
        """Zoom the text by `step` points -- Cmd/Ctrl+wheel and Cmd/Ctrl +/-.
        This editor only, and not saved; the preference is the default."""
        f = self.font()
        size = f.pointSize() + step
        if size < self._MIN_POINT_SIZE:
            return
        f.setPointSize(size)
        self.setFont(f)
        # Tab stops are measured in the font, so they have to follow it.
        self.set_indent_size(self._indent_size)

    def set_font_size(self, size: float):
        """Set the text to `size` points -- a demo's @editfontsize. A
        fraction is kept (8.7), finer than the whole-point zoom steps; this
        editor only, and not saved, as with the zoom."""
        f = self.font()
        f.setPointSizeF(max(float(size), self._MIN_POINT_SIZE))
        self.setFont(f)
        self.set_indent_size(self._indent_size)

    def wheelEvent(self, event):
        # Qt reports macOS's Cmd as ControlModifier, so this is Cmd+wheel
        # there and Ctrl+wheel elsewhere. QPlainTextEdit's own Ctrl+wheel
        # zoom only works while read-only.
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            # Whole notches only: a trackpad sends a stream of small deltas,
            # and a point per event would fly through every size at once.
            self._wheel_zoom = getattr(self, "_wheel_zoom", 0) + event.angleDelta().y()
            steps = int(self._wheel_zoom / self._WHEEL_NOTCH)
            if steps:
                self._wheel_zoom -= steps * self._WHEEL_NOTCH
                self.step_font_size(steps)
            event.accept()
            return
        if event.modifiers() & Qt.KeyboardModifier.AltModifier:
            # Alt/Option+wheel steps the number at the text cursor -- see
            # number_scroll. Qt turns Alt+wheel into a HORIZONTAL scroll on
            # some platforms, so take whichever axis moved.
            d = event.angleDelta()
            self._wheel_num = getattr(self, "_wheel_num", 0) + (d.y() or d.x())
            steps = int(self._wheel_num / self._WHEEL_NOTCH)
            if steps:
                self._wheel_num -= steps * self._WHEEL_NOTCH
                self._step_number_at_cursor(steps)
            event.accept()
            return
        super().wheelEvent(event)

    def _step_number_at_cursor(self, steps: int):
        from belfryscad.window.number_scroll import step_number
        if self.isReadOnly():
            return
        cursor = self.textCursor()
        block = cursor.block()
        line = block.text()
        result = step_number(line, to_index(line, cursor.positionInBlock()), steps)
        if result is None:
            return
        new_line, new_col = result
        new_col = to_qt(new_line, new_col)
        # One edit block, so each notch is one undo step.
        cursor.beginEditBlock()
        cursor.setPosition(block.position())
        cursor.movePosition(QTextCursor.MoveOperation.EndOfBlock,
                            QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(new_line)
        cursor.endEditBlock()
        cursor.setPosition(block.position() + new_col)
        self.setTextCursor(cursor)

    def line_number_area_width(self):
        digits = max(1, len(str(self.blockCount())))
        return 6 + self._BP_W + self.fontMetrics().horizontalAdvance("9") * digits + 14

    def _update_line_number_area_width(self):
        self.setViewportMargins(self.line_number_area_width(), 0, 0, 0)
        # The gutter is part of the minimum, and widens by a digit as the
        # file passes 10/100/1000 lines.
        self._apply_min_width()

    def _update_line_number_area(self, rect, dy):
        if dy:
            self._line_number_area.scroll(0, dy)
        else:
            self._line_number_area.update(
                0, rect.y(), self._line_number_area.width(), rect.height()
            )
        if rect.contains(self.viewport().rect()):
            self._update_line_number_area_width()

    def line_number_area_paint_event(self, event):
        if self._fold_dirty and not self._fold_busy:
            self._fold_busy = True
            self._recompute_fold_regions()
            self._fold_dirty = False
            self._fold_busy = False

        painter = QPainter(self._line_number_area)
        # Asked at paint time, so switching appearance mid-session just
        # redraws correctly with no palette-change plumbing.
        gutter_bg, gutter_fg = gutter_colors()
        painter.fillRect(event.rect(), QColor(gutter_bg))

        block = self.firstVisibleBlock()
        block_number = block.blockNumber()
        top = round(self.blockBoundingGeometry(block).translated(self.contentOffset()).top())
        bottom = top + round(self.blockBoundingRect(block).height())

        lh = self.fontMetrics().height()
        bp_w = self._BP_W
        num_w = self._line_number_area.width() - 16 - bp_w
        bookmarked = set(self.bookmark_lines())
        breakpoints = self.breakpoint_lines()

        while block.isValid() and top <= event.rect().bottom():
            if block.isVisible() and bottom >= event.rect().top():
                # Breakpoint dot
                if block_number in breakpoints:
                    r = min(bp_w, lh) // 2 - 2
                    if r > 0:
                        cx = bp_w // 2
                        cy = top + lh // 2
                        painter.setPen(Qt.PenStyle.NoPen)
                        painter.setBrush(QColor("#E06C75"))
                        painter.drawEllipse(cx - r, cy - r, r * 2, r * 2)

                # Line number, on a pill when bookmarked -- beside the
                # breakpoint column, never in it, so both show at once.
                number = str(block_number + 1)
                pen = gutter_fg
                if block_number in bookmarked:
                    fill, pen = bookmark_pill_colors()
                    tw = self.fontMetrics().horizontalAdvance(number)
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(fill))
                    painter.drawRoundedRect(bp_w + num_w - tw - 4, top + 1, tw + 7, lh - 2, 4, 4)
                painter.setPen(QColor(pen))
                painter.drawText(
                    bp_w, top, num_w, lh,
                    Qt.AlignmentFlag.AlignRight,
                    number,
                )

                if block_number in self._fold_regions:
                    cx = bp_w + num_w + 7
                    cy = int(top) + lh // 2
                    painter.setPen(Qt.PenStyle.NoPen)
                    painter.setBrush(QColor(fold_arrow_color()))
                    if block_number in self._folded:
                        pts = [QPoint(cx - 3, cy - 4),
                               QPoint(cx + 3, cy),
                               QPoint(cx - 3, cy + 4)]
                    else:
                        pts = [QPoint(cx - 4, cy - 2),
                               QPoint(cx + 4, cy - 2),
                               QPoint(cx,     cy + 3)]
                    painter.drawPolygon(pts)

            block = block.next()
            top = bottom
            bottom = top + round(self.blockBoundingRect(block).height())
            block_number += 1

    # ------------------------------------------------------------------
    # Code folding
    # ------------------------------------------------------------------

    def _on_doc_changed(self):
        if not self._fold_busy:
            self._fold_dirty = True
        self._line_number_area.update()

    def _recompute_fold_regions(self):
        new_regions = _compute_fold_regions(self.document())
        stale = self._folded - set(new_regions.keys())
        for bn in stale:
            self._set_range_visible(bn, self._fold_regions.get(bn), True)
            self._folded.discard(bn)
        self._fold_regions = new_regions

    def _set_range_visible(self, start_bn: int, end_bn: int | None, visible: bool):
        if end_bn is None:
            return
        block = self.document().findBlockByNumber(start_bn + 1)
        while block.isValid() and block.blockNumber() <= end_bn:
            block.setVisible(visible)
            block = block.next()
        # beginEditBlock/endEditBlock forces Qt to recalculate the document layout,
        # which is required for block visibility changes to take effect visually.
        cursor = QTextCursor(self.document())
        cursor.beginEditBlock()
        cursor.endEditBlock()
        self._update_line_number_area_width()
        self._line_number_area.update()
        self.viewport().update()

    def _current_fold_regions(self) -> dict[int, int]:
        if self._fold_dirty:
            self._recompute_fold_regions()
            self._fold_dirty = False
        return self._fold_regions

    def fold_at(self, block_number: int) -> int | None:
        """The innermost foldable block holding line `block_number`: its
        first line, or None."""
        inner = [s for s, e in self._current_fold_regions().items() if s <= block_number <= e]
        return max(inner) if inner else None

    def toggle_fold_at(self, block_number: int):
        """Edit > Fold/Unfold (#928): the innermost block around the line."""
        start = self.fold_at(block_number)
        if start is not None:
            self.toggle_fold(start)
            self._caret_out_of_folds()

    def fold_all(self):
        """Edit > Fold/Unfold All, as OpenSCAD's (QScintilla's foldAll): fold
        every outermost block if the first one is open, else unfold them all."""
        regions = self._current_fold_regions()
        tops, end = [], -1
        for start in sorted(regions):
            if start > end:
                tops.append(start)
                end = regions[start]
        if not tops:
            return
        self._fold_busy = True
        if tops[0] not in self._folded:
            for start in tops:
                if start not in self._folded:
                    self._folded.add(start)
                    self._set_range_visible(start, regions[start], False)
        else:
            for start in sorted(self._folded):
                self._folded.discard(start)
                self._set_range_visible(start, regions.get(start), True)
        self._fold_busy = False
        self._caret_out_of_folds()

    def _caret_out_of_folds(self):
        """A caret left on a line just folded away goes to the fold's
        first line, which is still shown."""
        block = self.textCursor().block()
        if block.isVisible():
            return
        while block.isValid() and not block.isVisible():
            block = block.previous()
        if block.isValid():
            cursor = QTextCursor(block)
            self.setTextCursor(cursor)

    def toggle_fold(self, block_number: int):
        self._current_fold_regions()
        if block_number not in self._fold_regions:
            return
        end_bn = self._fold_regions[block_number]
        self._fold_busy = True
        if block_number in self._folded:
            self._folded.discard(block_number)
            self._set_range_visible(block_number, end_bn, True)
        else:
            self._folded.add(block_number)
            self._set_range_visible(block_number, end_bn, False)
        self._fold_busy = False
        self._update_line_number_area_width()
        self._line_number_area.update()

    def set_indent_with_tabs(self, enabled: bool):
        """Whether indenting writes tabs (#840). Off by default, and either
        way a line's existing indent is kept as written: Enter copies it,
        and only a line Indent or Undent changes is rewritten, in this
        mode's characters -- a whole level per tab, spaces for any part of
        one. On, Tab typed mid-line is a real tab, so text after it stays
        on its stop as the text before it grows."""
        self._indent_with_tabs = enabled

    def _indent_text(self, width: int) -> str:
        """Leading whitespace `width` columns wide, in this mode's characters."""
        if self._indent_with_tabs:
            n = self._indent_size
            return "\t" * (width // n) + " " * (width % n)
        return " " * width

    def set_auto_close(self, enabled: bool):
        """Whether typing an opening bracket or quote adds its closer (#830).

        Off by default: some people rely on it and some cannot stand it, so
        it is a preference rather than a decision. On, it follows VS Code:
        the pair is added only before whitespace, the end of the line or
        another closer, never in a comment or string; typing the closer it
        added steps over it; Backspace between the two deletes both; Enter
        between brackets puts the closer on a line of its own; and an opener
        typed over a selection wraps it."""
        self._auto_close = enabled
        self._auto_closed.clear()

    def _auto_closed_at(self, pos: int):
        """The auto-closed closer at `pos`, if there is one still there."""
        doc = self.document()
        self._auto_closed = [c for c in self._auto_closed
                             if doc.characterAt(c.position()) in _AUTO_PAIRS.values()]
        return next((c for c in self._auto_closed if c.position() == pos), None)

    def _in_comment_or_string(self, pos: int) -> bool:
        block = self.document().findBlock(pos)
        before = block.text()[:to_index(block.text(), pos - block.position())]
        prev = block.previous().userState() if block.previous().isValid() else -1
        spans, _strings, _brackets, in_comment, in_string = _scan_line(
            before, prev >= 0 and bool(prev & 1), prev >= 0 and bool(prev & 2))
        line_comment = bool(spans) and before[spans[-1][0]:spans[-1][0] + 2] == "//"
        return in_comment or in_string or line_comment

    def _handle_auto_close(self, event) -> bool:
        """Auto-closing pairs, when the preference is on; True if handled."""
        if not self._auto_close or self.isReadOnly():
            return False
        if event.modifiers() & ~(Qt.KeyboardModifier.ShiftModifier
                                 | Qt.KeyboardModifier.KeypadModifier):
            return False
        doc, cursor = self.document(), self.textCursor()
        pos, text = cursor.position(), event.text()
        prev = doc.characterAt(pos - 1) if pos > 0 else ""
        nxt = doc.characterAt(pos)
        if cursor.hasSelection():
            if text not in _AUTO_PAIRS or self._in_comment_or_string(cursor.selectionStart()):
                return False
            start, end = cursor.selectionStart(), cursor.selectionEnd()
            cursor.beginEditBlock()
            cursor.setPosition(end)
            cursor.insertText(_AUTO_PAIRS[text])
            cursor.setPosition(start)
            cursor.insertText(text)
            cursor.endEditBlock()
            cursor.setPosition(start + 1)
            cursor.setPosition(end + 1, QTextCursor.MoveMode.KeepAnchor)
            self.setTextCursor(cursor)
            return True
        tracked = self._auto_closed_at(pos)
        if event.key() == Qt.Key.Key_Backspace:
            if tracked is None or _AUTO_PAIRS.get(prev) != nxt:
                return False
            cursor.beginEditBlock()
            cursor.deletePreviousChar()
            cursor.deleteChar()
            cursor.endEditBlock()
            return True
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            # `not prev` first: at the start of the file prev is "", which
            # `in` finds in any string -- and then _AUTO_PAIRS[""] raised,
            # so Enter there did nothing (#1023).
            if not prev or prev not in _OPENERS or _AUTO_PAIRS[prev] != nxt:
                return False
            line = cursor.block().text()
            indent = line[:len(line) - len(line.lstrip())]
            cursor.beginEditBlock()
            cursor.insertText("\n" + indent + self._indent_text(self._indent_size))
            mid = cursor.position()
            cursor.insertText("\n" + indent)
            cursor.endEditBlock()
            cursor.setPosition(mid)
            self.setTextCursor(cursor)
            return True
        if tracked is not None and text == nxt:     # step over the closer it added
            self._auto_closed.remove(tracked)
            cursor.movePosition(QTextCursor.MoveOperation.Right)
            self.setTextCursor(cursor)
            return True
        if text not in _AUTO_PAIRS or self._in_comment_or_string(pos):
            return False
        if nxt and not (nxt.isspace() or nxt in "\0)]};,"):
            return False
        if text == '"' and (prev.isalnum() or prev in '_"'):
            return False
        cursor.insertText(text + _AUTO_PAIRS[text])
        cursor.movePosition(QTextCursor.MoveOperation.Left)
        self.setTextCursor(cursor)
        mark = QTextCursor(doc)
        mark.setPosition(pos + 1)
        self._auto_closed.append(mark)
        if text == "(":
            self.show_argument_hint()
        return True

    def set_append_line_on_down(self, enabled: bool):
        """Whether a plain Down arrow on the last line appends one.

        Off by default: every other editor stops at the end of the file,
        and the surprise of a document that grows while you navigate it is
        what issue #378 reported. Kept as a setting rather than removed
        because it was a deliberate convenience for whoever wants it.
        """
        self._append_line_on_down = enabled

    def set_highlight_current_line(self, enabled: bool):
        """Preferences > Editor > Highlight the current line (on by
        default, as OpenSCAD's)."""
        self._highlight_current_line = enabled
        self._update_current_line()

    def _update_current_line(self):
        """A full-width band behind the cursor's line.

        Derived from the editor's own background rather than a fixed colour,
        so it is a faint shade of whatever the theme is: darker on a light
        background, lighter on a dark one. Every other marker paints over it.
        """
        self._current_line_selection = []
        if self._highlight_current_line:
            base = self.palette().color(QPalette.ColorRole.Base)
            fmt = QTextCharFormat()
            fmt.setBackground(base.darker(106) if base.lightnessF() > 0.5 else base.lighter(135))
            fmt.setProperty(QTextFormat.Property.FullWidthSelection, True)
            sel = QTextEdit.ExtraSelection()
            sel.format = fmt
            sel.cursor = self.textCursor()
            sel.cursor.clearSelection()
            self._current_line_selection = [sel]
        self._refresh_extra_selections()

    def set_indent_size(self, size: int):
        self._indent_size = size
        self.setTabStopDistance(self.fontMetrics().horizontalAdvance(" ") * size)
        self._indent_guides.update()

    def set_error_location(self, line, col):
        fmt = QTextCharFormat()
        fmt.setUnderlineStyle(QTextCharFormat.UnderlineStyle.SpellCheckUnderline)
        fmt.setUnderlineColor(QColor("#F44747"))
        # findBlockByNumber, NOT findBlockByLineNumber: the latter counts
        # LAYOUT lines, so with word wrap on a long line occupies several and
        # every lookup below it lands on an earlier block -- the debugger
        # highlighting a blank line or a comment (#432). Blocks are source
        # lines whatever the wrapping.
        block = self.document().findBlockByNumber(line - 1)
        if not block.isValid():
            return
        # The parser's column counts UTF-8 bytes, not Qt's UTF-16 units.
        cursor_start = block.position() + byte_column_to_qt(block.text(), col - 1)
        cursor_end = block.position() + block.length() - 1
        sel = QTextEdit.ExtraSelection()
        sel.format = fmt
        sel.cursor = self.textCursor()
        sel.cursor.setPosition(cursor_start)
        sel.cursor.setPosition(cursor_end, sel.cursor.MoveMode.KeepAnchor)
        self._error_selections = [sel]
        self._refresh_extra_selections()

    def error_position(self) -> int | None:
        """Where the marked error starts (a document position), or None."""
        return self._error_selections[0].cursor.selectionStart() if self._error_selections else None

    def clear_errors(self):
        if not self._error_selections:
            return  # called on every keystroke; nothing to repaint
        self._error_selections = []
        self._refresh_extra_selections()

    def set_coverage(self, spans, tint_covered: bool = True, to_char=None):
        """Tint each coverage span: red where it never ran, green where it
        did (or nothing, with tint_covered off).

        `spans` carry the evaluator's BYTE offsets into the file it parsed;
        `to_char` maps one onto a document position, and is None when the
        two coincide (ASCII, LF) -- see coverage.document_offset_map.

        Nested spans are flattened to DISJOINT runs, innermost winning. The
        evaluator emits a span per statement, per body and per branch arm,
        so a module body encloses everything inside it; painting each as its
        own translucent selection stacked the alpha, and deeply nested code
        came out as a muddy brown that meant nothing. Innermost is also the
        right answer semantically: an uncovered statement inside a covered
        body is uncovered.
        """
        uncovered = QTextCharFormat()
        uncovered.setBackground(QColor(255, 120, 120, 70))
        covered = QTextCharFormat()
        covered.setBackground(QColor(120, 220, 120, 55))
        doc = self.document()
        length = doc.characterCount() - 1

        items = []
        for s in spans:
            a, b = int(s["start"]), int(s["end"])
            if to_char is not None:
                a, b = to_char(a), to_char(b)
            a = max(0, min(a, length))
            b = max(a, min(b, length))
            if b > a:
                items.append((a, b, s["hits"] == 0))

        text = doc.toPlainText()
        sels = []
        for a, b, is_uncovered in _flatten_spans(items):
            if not is_uncovered and not tint_covered:
                continue
            # Tint code, not the whitespace around it -- one selection per
            # LINE, from its first non-space character to its last. Trimming
            # only the run's two ends is not enough: a run covering a whole
            # covered module has every newline and indent INSIDE it, which
            # is what painted a bar of colour down the indent column.
            # Whitespace within a line stays tinted, or the tint breaks up
            # into one stripe per token.
            # a, b are Qt positions; _line_segments works in Python indices.
            for x, y in _line_segments(text, to_index(text, a), to_index(text, b)):
                x, y = to_qt(text, x), to_qt(text, y)
                sel = QTextEdit.ExtraSelection()
                sel.format = uncovered if is_uncovered else covered
                c = QTextCursor(doc)
                c.setPosition(x)
                c.setPosition(y, QTextCursor.MoveMode.KeepAnchor)
                sel.cursor = c
                sels.append(sel)
        self._coverage_selections = sels
        self._refresh_extra_selections()

    def clear_coverage(self):
        if not self._coverage_selections:
            return
        self._coverage_selections = []
        self._refresh_extra_selections()

    def include_target_at(self, pos) -> str | None:
        """The <path> of the include/use statement under widget point `pos`."""
        from belfryscad.scad_deps import _USE_INCLUDE_RE
        cursor = self.cursorForPosition(pos)
        col = cursor.positionInBlock()
        for m in _USE_INCLUDE_RE.finditer(cursor.block().text()):
            if m.start() <= col <= m.end():
                return m.group(1).strip()
        return None

    def mousePressEvent(self, event):
        # Clicking elsewhere ends the nudge, as it ends any other selection.
        self.disarm_value_nudge()
        # Cmd-click (Ctrl off macOS) on an include/use opens the file, as
        # OpenSCAD's Ctrl-click does (#809).
        if (event.button() == Qt.MouseButton.LeftButton
                and event.modifiers() & Qt.KeyboardModifier.ControlModifier):
            target = self.include_target_at(event.position().toPoint())
            if target:
                self.open_include_requested.emit(target)
                event.accept()
                return
        super().mousePressEvent(event)

    def focusInEvent(self, event):
        self.views.active = self
        self.view_focused.emit()
        super().focusInEvent(event)

    def setReadOnly(self, read_only: bool):
        """For every view of the file: an Edit-as dialog's lock, or a
        read-only file, must not leave a split editable."""
        for v in self.views:
            QPlainTextEdit.setReadOnly(v, read_only)

    def focusOutEvent(self, event):
        # Switching tabs or clicking the viewport ends it too -- otherwise
        # the status bar keeps promising arrow keys this editor no longer
        # receives. The context menu is a popup and takes no focus, so
        # arming through it survives.
        self.disarm_value_nudge()
        self.hide_argument_hint()
        super().focusOutEvent(event)

    def arm_value_nudge(self, span):
        """Arm arrow-key nudging on `span` until Escape or a click.

        Armed rather than stepped from a submenu: a nudge is meant to be
        repeated, and picking a fixed step off a menu each time is no
        faster than typing the number.
        """
        self._nudge_span = span
        self.set_selection(span[0], span[1])
        self.value_nudge_status.emit(self._nudge_status_text())

    def disarm_value_nudge(self):
        if self._nudge_span is not None:
            self._nudge_span = None
            self.clear_selection()
            self.value_nudge_status.emit("")

    def _nudge_status_text(self) -> str:
        """What the status bar says while a value is armed.

        Arming is modal and leaves no other mark on the window -- without a
        message the arrow keys would silently mean something new. It names
        the step sizes because they change with what is armed: degrees for
        an angle, units for anything else.
        """
        from belfryscad.window.scad_format import is_angle_value
        start, end = self._nudge_span
        text = self.toPlainText()
        coarse = _modifier_label(Qt.KeyboardModifier.ShiftModifier)
        fine = _modifier_label(Qt.KeyboardModifier.ControlModifier)
        steps = (("15\u00b0", "90\u00b0", "1\u00b0")
                 if is_angle_value(text, start) else ("1", "10", "0.1"))
        return ("Adjusting %s \u2014 \u2191/\u2193 by %s, %s %s, %s %s "
                "\u2014 Esc to stop"
                % (text[start:end], steps[0], coarse, steps[1], fine, steps[2]))

    def _handle_value_nudge(self, event) -> bool:
        """Up/Down step the armed value; Escape disarms. True if consumed."""
        span = self._nudge_span
        if span is None:
            return False
        if event.key() == Qt.Key.Key_Escape:
            self.disarm_value_nudge()
            return True
        direction = {Qt.Key.Key_Up: 1, Qt.Key.Key_Down: -1}.get(event.key())
        if direction is None:
            return False
        from belfryscad.window.scad_format import is_angle_value, nudge_component
        from belfryscad.window.viewport import (ROTATION_NUDGE_STEPS,
                                                _key_nudge_magnitude)
        text = self.toPlainText()
        start, end = span
        if end > len(text):
            self.disarm_value_nudge()
            return True
        magnitude = _key_nudge_magnitude(event.modifiers())
        # An angle wants quarter turns, 15s and single degrees; a length
        # wants units. Same coarse/normal/fine relationship either way.
        step = (ROTATION_NUDGE_STEPS[magnitude] if is_angle_value(text, start)
                else magnitude) * direction
        new_text = nudge_component(text[start:end], step, "add")
        self._nudge_span = (start, start + len(new_text))
        self.value_nudged.emit(start, end, new_text)
        return True

    def set_selection(self, start_offset: int, end_offset: int):
        """Highlight [start_offset, end_offset): Python indices into the
        text, like every source span once it is in BelfrySCAD."""
        text = self.toPlainText()
        start_offset, end_offset = to_qt(text, start_offset), to_qt(text, end_offset)
        fmt = QTextCharFormat()
        fmt.setBackground(QColor("#ADD6FF"))
        sel = QTextEdit.ExtraSelection()
        sel.format = fmt
        sel.cursor = self.textCursor()
        sel.cursor.setPosition(start_offset)
        sel.cursor.setPosition(end_offset, sel.cursor.MoveMode.KeepAnchor)
        self._selection_extra = [sel]
        self._refresh_extra_selections()
        # Scroll to the selected node, in the view last worked in
        view = self.views.active
        c = view.textCursor()
        c.setPosition(start_offset)
        view.setTextCursor(c)
        view.ensureCursorVisible()

    def event(self, event):
        if event.type() == QEvent.Type.ShortcutOverride:
            if (event.matches(QKeySequence.StandardKey.Undo)
                    or event.matches(QKeySequence.StandardKey.Redo)):
                event.ignore()
                return True
            # Tab given to some other command is that command's key here too.
            role = self._tab_role(event)
            if role is not None and role not in ("indent", "undent", "free"):
                event.ignore()
                return True
        return super().event(event)

    def _tab_role(self, event):
        """What Tab or Shift+Tab does here, or None for any other key (#830).

        The editor handles both itself rather than through Edit > Indent and
        Undent, because Tab with nothing selected types. But they are only
        Indent's and Undent's keys by default: "indent"/"undent" while that
        command still has the key, "free" when no command does (Tab then
        types, Shift+Tab does nothing), and "command" when another command
        has it, whose shortcut it then is. In a window without those menus,
        a dialog's editor, they keep their default meaning."""
        if event.key() not in (Qt.Key.Key_Tab, Qt.Key.Key_Backtab):
            return None
        mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        if mods & ~Qt.KeyboardModifier.ShiftModifier:
            return None
        shift = event.key() == Qt.Key.Key_Backtab or bool(mods)
        name = "Shift+Tab" if shift else "Tab"
        actions = self.window().findChildren(QAction)
        if not any(a.property("editorKey") for a in actions):
            return "undent" if shift else "indent"
        for a in actions:
            if a.isEnabled() and any(
                    k.toString(QKeySequence.SequenceFormat.PortableText) == name
                    for k in a.shortcuts()):
                return a.property("editorKey") or "command"
        return "free"

    def viewportEvent(self, event):
        """Hover a colour literal, get a swatch of it.

        On the VIEWPORT, not on `event()`: a QAbstractScrollArea's tooltip
        events are delivered to the viewport, so an `event()` override
        never sees them. The position is in viewport coordinates either
        way, which is what `cursorForPosition` wants.
        """
        if event.type() == QEvent.Type.ToolTip:
            self._show_color_tooltip(event)
            return True
        return super().viewportEvent(event)

    def _show_color_tooltip(self, event):
        """A swatch for the colour literal under `event`, or no tooltip.

        Silent when there is nothing there -- a tooltip saying "not a
        colour" on every hover would be worse than none, the same rule the
        argument hint follows.
        """
        from belfryscad.window.color_literals import describe, find_color_literal

        cursor = self.cursorForPosition(event.pos())
        line = cursor.block().text()
        hit = find_color_literal(line, to_index(line, cursor.positionInBlock()))
        if hit is None:
            QToolTip.hideText()
            return
        _start, _end, color = hit
        # A table cell's bgcolor is the one way Qt's rich-text subset will
        # paint a block of colour: a `data:` image URI is not loaded, and a
        # styled <span> colours only as far as its text goes.
        QToolTip.showText(event.globalPos(), (
            '<table cellspacing="0" cellpadding="2"><tr>'
            f'<td bgcolor="{color.name(QColor.NameFormat.HexRgb)}">'
            '&nbsp;&nbsp;&nbsp;&nbsp;</td>'
            f'<td>&nbsp;{describe(color)}</td></tr></table>'), self)

    def _handle_line_scroll(self, event) -> bool:
        """Ctrl+Up/Down scrolls the view a line, as OpenSCAD's editor and
        most others do (#951), moving the caret only as far as it takes to
        stay on screen (Scintilla's LineScrollUp/Down). The physical Ctrl
        key, which Qt reports as Meta on macOS, where Cmd+Up/Down keep their
        start/end-of-document meaning. True if consumed."""
        ctrl = (Qt.KeyboardModifier.MetaModifier if sys.platform == "darwin"
                else Qt.KeyboardModifier.ControlModifier)
        # Masked: macOS reports arrow keys with KeypadModifier set as well.
        mods = event.modifiers() & ~Qt.KeyboardModifier.KeypadModifier
        if mods != ctrl or event.key() not in (Qt.Key.Key_Up, Qt.Key.Key_Down):
            return False
        up = event.key() == Qt.Key.Key_Up
        self.verticalScrollBar().triggerAction(
            QAbstractSlider.SliderAction.SliderSingleStepSub if up
            else QAbstractSlider.SliderAction.SliderSingleStepAdd)
        # Scrolling up pushes the caret toward the bottom edge, so it steps
        # up to stay in view, and the other way round.
        cursor = self.textCursor()
        step = QTextCursor.MoveOperation.Up if up else QTextCursor.MoveOperation.Down
        while True:
            rect = self.cursorRect(cursor)
            if (rect.bottom() <= self.viewport().height() if up else rect.top() >= 0):
                break
            if not cursor.movePosition(step):
                break
        self.setTextCursor(cursor)
        return True

    def keyPressEvent(self, event):
        if self._handle_value_nudge(event):
            event.accept()
            return
        if self._completer.popup().isVisible():
            if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter, Qt.Key.Key_Tab):
                idx = self._completer.popup().currentIndex()
                if idx.isValid():
                    self._insert_completion(idx.data())
                self._completer.popup().hide()
                return
            if event.key() == Qt.Key.Key_Escape:
                self._completer.popup().hide()
                return
        if event.key() == Qt.Key.Key_Escape and self._arg_hint_open is not None:
            self.hide_argument_hint()
            return
        if (event.matches(QKeySequence.StandardKey.Undo)
                or event.matches(QKeySequence.StandardKey.Redo)):
            event.ignore()
            return
        if self._handle_auto_close(event):
            return
        if self._handle_line_scroll(event):
            return
        # Before the Key_Down handling below, which appends a line at the
        # end of the document -- Option-Down on the last line must not do
        # that. Alt has to be tested by bit rather than by equality:
        # macOS reports arrow keys with KeypadModifier set as well.
        mods = event.modifiers()
        if (mods & Qt.KeyboardModifier.AltModifier
                and not mods & (Qt.KeyboardModifier.ShiftModifier
                                | Qt.KeyboardModifier.ControlModifier
                                | Qt.KeyboardModifier.MetaModifier)
                and event.key() in (Qt.Key.Key_Up, Qt.Key.Key_Down)):
            self._move_lines(-1 if event.key() == Qt.Key.Key_Up else 1)
            return
        if event.key() in (Qt.Key.Key_Return, Qt.Key.Key_Enter):
            cursor = self.textCursor()
            block_text = cursor.block().text()
            # Copied as written: counted and re-typed as spaces, a line
            # indented with tabs began a line indented by one space per tab.
            indent = block_text[:len(block_text) - len(block_text.lstrip())]
            # Split inside the indent: what is left of it moves down with
            # the text, so only the part before the cursor is re-typed.
            indent = indent[:cursor.positionInBlock()]
            # ONE level if the line leaves any bracket open -- not one per
            # bracket. `foo({` indents the same as `foo(`, which keeps a
            # line that opens several at once from marching off to the
            # right.
            #
            # Replaces the old "does the line END with an opener" test,
            # which missed a line broken mid-call (`foo(a,`) and fired on
            # complete statements that merely began with `function`/`module`.
            #
            # Measured up to the CURSOR, not the whole line: text after it
            # moves down too, so it is the depth at the split that decides
            # where the new line sits.
            before = block_text[:to_index(block_text, cursor.positionInBlock())]
            if unmatched_open_brackets(before):
                indent += self._indent_text(self._indent_size)
            # Typed here rather than by QPlainTextEdit, whose Shift+Enter
            # inserts a U+2028 line separator: it looks like a line break,
            # and the parser rejects it as an unexpected character (#949).
            self.insertPlainText("\n" + indent)
            self.ensureCursorVisible()
            return
        if event.key() == Qt.Key.Key_Backspace:
            cursor = self.textCursor()
            if not cursor.hasSelection():
                block_text = cursor.block().text()
                pos_in_block = cursor.positionInBlock()
                before_cursor = block_text[:to_index(block_text, pos_in_block)]
                n = self._indent_size
                # Unindent a whole level only from an indent STOP. A line
                # indented by a number of spaces that is not a multiple of
                # the indent size has extra spaces past the last stop, and
                # backspacing on one of those should remove just that space
                # -- previously it swallowed a full level, so a 6-space
                # indent jumped to 2 rather than stepping back to 5.
                if (before_cursor and not before_cursor.strip(" ")
                        and len(before_cursor) >= n and len(before_cursor) % n == 0):
                    for _ in range(n):
                        cursor.deletePreviousChar()
                    return
                # Anything else falls through to the ordinary single-character
                # delete, which is also what a tab-containing indent wants:
                # len() counts a tab as one column, so its multiples mean
                # nothing here.
        if event.key() == Qt.Key.Key_Down and self._append_line_on_down:
            # Never while EXTENDING A SELECTION: Shift+Down at the last line
            # has to stop there like every other way of selecting to the end
            # does (drag, Shift+PageDown). Inserting a line instead both
            # edits the document the user was only trying to select and
            # drops the selection they had built up (issue #378).
            #
            # Any other modifier is left alone too -- Ctrl/Cmd+Down and the
            # like mean "move somewhere", never "type something".
            extending = event.modifiers() & (
                Qt.KeyboardModifier.ShiftModifier | Qt.KeyboardModifier.ControlModifier
                | Qt.KeyboardModifier.MetaModifier | Qt.KeyboardModifier.AltModifier)
            cursor = self.textCursor()
            if not extending and cursor.block() == self.document().lastBlock():
                cursor.movePosition(cursor.MoveOperation.EndOfBlock)
                cursor.insertText("\n")
                self.setTextCursor(cursor)
                return
        role = self._tab_role(event)
        if role == "indent" or (role == "free" and event.key() == Qt.Key.Key_Tab):
            # Tab indents LINES only when lines are selected. With nothing
            # selected it types, like it does in every other editor -- it
            # used to indent the line the cursor happened to be on, so
            # pressing it after `x=0;` moved the statement instead of
            # inserting anything (#433). No longer Indent's key, it only types.
            if role == "indent" and self.textCursor().hasSelection():
                self._indent_lines()
            else:
                self._insert_indent_at_cursor()
            return
        if role == "undent":
            self._unindent_lines()
            return
        if role is not None:
            return
        if event.text() in ('}', ']', ')'):
            cursor = self.textCursor()
            block_text = cursor.block().text()
            # On a line that is pure whitespace so far, line the closer up
            # with the line holding its partner (#767). With no partner,
            # step back to the previous STOP, as Shift+Tab does.
            if not block_text.strip():
                text = self.toPlainText()
                before = text[:to_index(text, cursor.block().position())]
                indent = opener_indent(before, event.text())
                if indent is None:      # unmatched: one step back, as before
                    indent = self._indent_text(self._prev_indent_stop(self._leading_width(block_text)))
                cursor.movePosition(cursor.MoveOperation.StartOfBlock)
                cursor.movePosition(cursor.MoveOperation.EndOfBlock,
                                    cursor.MoveMode.KeepAnchor)
                cursor.insertText(indent)
        super().keyPressEvent(event)
        text = event.text()
        if text and (text.isalnum() or text == '_'):
            self._update_completer_popup()
        elif self._completer.popup().isVisible():
            self._completer.popup().hide()
        if text == '(':
            self.show_argument_hint()

    def toPlainText(self) -> str:
        """The text exactly as loaded or typed.

        QPlainTextEdit's own turns every non-breaking space (U+00A0) into a
        plain space, and a U+2028 line separator into a newline. So a file
        holding one never matched its own copy on disk -- Automatic Reload
        and Render then reloaded and re-rendered it forever -- and saving
        silently rewrote those characters. The raw text keeps them; only
        the paragraph separators between blocks need turning back into
        newlines, one character for one, so every position is unchanged."""
        return self.document().toRawText().replace("\u2029", "\n")

    def replace_text(self, start: int, end: int, new_text: str):
        """replace_span with PYTHON indices into toPlainText(), which is
        what anything computed by slicing or searching the text has."""
        text = self.toPlainText()
        self.replace_span(to_qt(text, start), to_qt(text, end), new_text)

    def replace_span(self, start: int, end: int, new_text: str):
        """Replace document text in [start, end) with new_text. Native Qt
        undo is disabled on this widget (see __init__); this just fires
        document().contentsChanged like any other edit, which MainWindow's
        _on_editor_changed already captures into the app's own undo stack
        (_TextEditCmd) — no extra undo wiring needed here."""
        cursor = QTextCursor(self.document())
        cursor.setPosition(start)
        cursor.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
        cursor.insertText(new_text)

    def _open_bosl2_docs(self, word: str):
        """Open the BOSL2 wiki at the entry for `word`, in the user's
        browser -- the wiki pages carry rendered example images, which is
        most of what makes them worth reading."""
        from belfryscad.window import bosl2_docs
        # ponytail: the index fetch is synchronous under a wait cursor; it
        # is one 150KB GET, cached for a week afterwards. Move it to a
        # worker thread if the freeze on a slow link ever bites.
        QApplication.setOverrideCursor(cursors.shape(Qt.CursorShape.WaitCursor))
        try:
            entry = bosl2_docs.lookup(word)
        except Exception as e:
            QApplication.restoreOverrideCursor()
            QMessageBox.warning(self, "BOSL2 Documentation",
                                f"Could not reach the BOSL2 wiki:\n{e}")
            return
        QApplication.restoreOverrideCursor()
        if entry is None:
            QMessageBox.information(
                self, "BOSL2 Documentation",
                f"BOSL2 documents nothing called '{word}'.")
            return
        QDesktopServices.openUrl(QUrl(entry.url))

    def _reformat_selection(self, start: int, end: int, selected_text: str,
                            profile_name: str | None = None):
        """Reformat Selection context-menu action: replace [start, end) with
        format_scad's pretty-printed output, re-based to the selection's own
        current indentation (so reformatting a nested block doesn't yank it
        out to column 0).

        `profile_name` picks how freely lines may be broken (#466)."""
        from belfryscad.window.scad_format import (DEFAULT_PROFILE, PROFILES,
                                                   format_scad)
        profile = PROFILES.get(profile_name) or PROFILES[DEFAULT_PROFILE]
        block = self.document().findBlock(start)
        prefix = block.text()[:to_index(block.text(), start - block.position())]
        base_indent = prefix if prefix.strip() == "" else ""
        formatted = format_scad(selected_text, self._indent_size,
                                profile, self.guide_width())
        # split() (not splitlines()) keeps a trailing '' entry when
        # formatted ends in '\n' (the normal case), so the reformatted
        # block's own trailing newline is preserved and doesn't glue its
        # last line to whatever follows the selection.
        lines = formatted.split("\n")
        # The first line continues from whatever indentation the document
        # already has immediately before `start` (untouched -- it's outside
        # the replaced span), so only later lines need base_indent added.
        new_lines = lines[:1] + [base_indent + ln if ln else ln for ln in lines[1:]]
        new_text = "\n".join(new_lines)
        # format_scad always ends non-empty output in '\n'; match the
        # original selection's own trailing-newline-or-not (tolerating
        # trailing indentation *after* that newline, e.g. a selection
        # ending "...;\n  " right before an unselected "}") so we don't
        # introduce a blank line by doubling up with whatever follows.
        had_trailing_newline = bool(re.search(r'\n[ \t]*$', selected_text))
        if not had_trailing_newline and new_text.endswith("\n"):
            new_text = new_text[:-1]
        # No source_edited_externally: reformatting only moves whitespace, so
        # the geometry cannot have changed, and re-rendering mid-edit reports
        # syntax errors for code the user is still in the middle of writing
        # (#537).
        self.replace_span(start, end, new_text)

    #: Lines of context a jumped-to line should keep above and below it.
    #: Three is enough to see the statement a match sits in without the
    #: view lurching for a match that was already comfortably on screen.
    SCROLL_MARGIN_LINES = 3

    def center_unless_comfortable(self, margin_lines: int | None = None):
        """Scroll so the caret keeps `margin_lines` of context, or centre it.

        ensureCursorVisible() scrolls the MINIMUM, so a match found just
        past the edge lands flush against it with nothing around it to read
        (#505). Same rule the undo jump has used since #389 -- off-screen
        centres, on-screen leaves the scroll alone -- except that "on
        screen" here means far enough in to see context, not merely inside
        the viewport by a pixel.

        Nothing special is needed for a match near the first or last line:
        centreCursor() cannot scroll past the document, so it stops with the
        caret as near the middle as the document allows.
        """
        margin = (self.SCROLL_MARGIN_LINES if margin_lines is None
                  else margin_lines) * max(1, self.fontMetrics().lineSpacing())
        self.ensureCursorVisible()      # on screen at all, first
        rect = self.cursorRect()
        if rect.top() < margin or rect.bottom() > self.viewport().height() - margin:
            self.centerCursor()

    def guide_width(self) -> int:
        """The rightmost column guide, or 80 with guides off or unset.

        Somebody keeping a guide at 67 and another at 100 means the 67 for
        code and the 100 for prose, so the wider one is the text width. Both
        the comment reflow (#467) and the reformatter (#466) measure against
        it, so the formatter and the line you are eyeing agree -- the
        reformatter used to wrap at a hard-coded 80 whatever you had set."""
        return max(self._column_guide._columns, default=80) or 80

    def ask_reflow_width(self) -> int | None:
        """Ask which column to wrap to, or None if cancelled.

        Asked rather than assumed: the width is the whole point of the
        operation and it changes between a code comment and a paragraph of
        documentation. The answer is remembered for the session, so
        reflowing a run of blocks is one keystroke each after the first."""
        from PySide6.QtWidgets import QInputDialog
        width, ok = QInputDialog.getInt(
            self, "Reflow Comment", "Wrap to column:",
            self._last_reflow_width or self.guide_width(), 20, 300)
        if not ok:
            return None
        self._last_reflow_width = width
        return width

    def _reflow_comment(self, first: int, last: int, width: int | None = None):
        """Rewrap comment lines `first..last` (inclusive block numbers),
        repeating each line's own `//` prefix. Asks for the width unless
        given one."""
        from belfryscad.window.scad_format import reflow_block_comment, reflow_comment
        if width is None:
            width = self.ask_reflow_width()
            if width is None:
                return
        doc = self.document()
        lines = [doc.findBlockByNumber(i).text() for i in range(first, last + 1)]
        new_lines = (reflow_comment(lines, width) if self._all_line_comments(lines)
                     else reflow_block_comment(lines, width, self._starts_in_block_comment(first)))
        if new_lines is None:
            return
        if new_lines == lines:
            return
        start_block = doc.findBlockByNumber(first)
        end_block = doc.findBlockByNumber(last)
        # No source_edited_externally: only comment text moved, so there is no
        # geometry to re-render -- and doing so mid-edit flags syntax errors in
        # the lines the user has not commented out yet (#537).
        self.replace_span(start_block.position(),
                          end_block.position() + qt_length(end_block.text()),
                          "\n".join(new_lines))

    def _reflow_target(self, cursor, use_selection=None):
        """(first, last) block numbers to reflow, or None.

        The lines must be SELECTED, and every one of them a whole-line
        comment. Reflow used to work from the caret too, taking the run of
        lines around it sharing its exact prefix -- which kept a
        `// Description:` header out of the body, but could not tell prose
        from the rest of a `//   ` body. A docsgen `//   .` spacer became a
        stray full stop mid-sentence and a markdown table was folded into
        the paragraph, destroying both (#467). What the author meant by a
        given line is not recoverable from its prefix, so the author says
        so by selecting it.
        """
        from belfryscad.window.scad_format import reflow_block_comment
        if not (cursor.hasSelection() if use_selection is None else use_selection):
            return None
        doc = self.document()
        first, last = self._selected_block_range(cursor)
        lines = [doc.findBlockByNumber(i).text() for i in range(first, last + 1)]
        if self._all_line_comments(lines):
            return first, last
        # Or the text of a /* ... */ comment (#567), which the highlighter
        # already knows about: it is what colours those lines.
        if reflow_block_comment(lines, 80, self._starts_in_block_comment(first)) is not None:
            return first, last
        return None

    @staticmethod
    def _all_line_comments(lines) -> bool:
        from belfryscad.window.scad_format import comment_prefix
        return all(comment_prefix(ln) is not None for ln in lines)

    def _starts_in_block_comment(self, block_number: int) -> bool:
        """Whether a /* comment is still open at the start of that line: the
        highlighter's state for the line before it, bit 0 (see
        ScadHighlighter.highlightBlock)."""
        prev = self.document().findBlockByNumber(block_number).previous()
        return prev.isValid() and prev.userState() >= 0 and bool(prev.userState() & 1)

    def _selected_block_range(self, cursor):
        """(first, last) block numbers the cursor's selection covers.

        With no selection that is the cursor's own line, twice, so callers
        that treat "the current line" and "the selected lines" alike need
        no branch.

        A selection ending exactly at a block start does not include that
        block: dragging down to the next line's column 0 highlights no text
        on it, and acting on it would touch a line the user cannot see
        selected.
        """
        doc = self.document()
        first = doc.findBlock(cursor.selectionStart()).blockNumber()
        last = doc.findBlock(cursor.selectionEnd()).blockNumber()
        if last > first:
            end_cur = QTextCursor(doc)
            end_cur.setPosition(cursor.selectionEnd())
            if end_cur.atBlockStart():
                last -= 1
        return first, last

    def _leading_width(self, text: str) -> int:
        """The line's indent in columns: a tab reaches the next stop."""
        return len(self._leading(text).expandtabs(self._indent_size))

    @staticmethod
    def _leading(text: str) -> str:
        return text[:len(text) - len(text.lstrip())]

    def _set_leading(self, block, width: int):
        """Make `block`'s indent `width` columns, in this mode's characters.
        When the new indent extends or trims the old one, only the difference
        is inserted or removed at the line start, so a selection beginning
        there keeps its place as it always has."""
        old, new = self._leading(block.text()), self._indent_text(width)
        c = QTextCursor(block)
        if new.startswith(old):
            c.insertText(new[len(old):])
        elif old.startswith(new):
            c.movePosition(c.MoveOperation.Right, c.MoveMode.KeepAnchor, len(old) - len(new))
            c.removeSelectedText()
        else:
            c.movePosition(c.MoveOperation.Right, c.MoveMode.KeepAnchor, len(old))
            c.insertText(new)

    def _next_indent_stop(self, width: int) -> int:
        """The indent column at or after `width`, exclusive of `width` itself."""
        n = self._indent_size
        return width + (n - width % n)

    def _prev_indent_stop(self, width: int) -> int:
        """The indent column strictly before `width`, floored at 0.

        A width that is already ON a stop steps back a whole level; one that
        is not falls back to the stop below it, shedding only the extra
        spaces. So with size 4, 8 -> 4 but 6 -> 4 as well, not 2.
        """
        n = self._indent_size
        if width <= 0:
            return 0
        return max(0, (width - 1) // n * n)

    def _indent_lines(self):
        # Indent to the next STOP, not by a fixed amount: a line sitting at
        # column 6 with size 4 goes to 8, not 10. Otherwise a line that is
        # off-grid stays off-grid forever, which is what made the extra
        # spaces hard to get rid of in the first place.
        self._reindent_lines(self._next_indent_stop)

    def _insert_indent_at_cursor(self):
        """Spaces up to the next stop, measured from the CURSOR's column --
        so Tab at column 5 with size 4 adds 3, landing on 8, rather than
        always adding a full level and leaving the line off-grid."""
        cursor = self.textCursor()
        # From where the spaces land: a selection they replace starts there.
        if self._indent_with_tabs:
            cursor.insertText("\t")
            self.setTextCursor(cursor)
            return
        block = self.document().findBlock(cursor.selectionStart())
        before = block.text()[:to_index(block.text(), cursor.selectionStart() - block.position())]
        col = len(before.expandtabs(self._indent_size))
        cursor.insertText(" " * (self._next_indent_stop(col) - col))
        self.setTextCursor(cursor)

    def insert_template(self, content: str):
        """Replace the selection (or insert at the caret) with a template,
        one undo step, leaving the caret at its ^~^ marker. Continuation
        lines take the current line's indentation, so a block inserted
        inside a block lines up; tabs become this editor's indent."""
        cursor = self.textCursor()
        start = cursor.selectionStart()
        line = self.document().findBlock(start).text()
        text, at = expand_template(content, self._indent_text(self._indent_size),
                                   line[:len(line) - len(line.lstrip(" \t"))])
        cursor.insertText(text)
        # Qt positions count UTF-16 units, Python's len counts code points.
        cursor.setPosition(start + len(text[:at].encode("utf-16-le")) // 2)
        self.setTextCursor(cursor)

    def show_template_menu(self, at=None, cursor=None):
        """Edit > Insert Template: every template by name, in a popup at the
        caret. A template file that would not load is reported on the
        console, as OpenSCAD logs it, rather than silently missing.

        From the right-click menu, `at` is the click's global position and
        `cursor` where that menu acts: the popup opens there and the
        template goes in there, not at a caret the click may not have
        moved (#911)."""
        if self.isReadOnly():
            return
        from belfryscad.scad_templates import load
        templates, _builtins, errors = load()
        for e in errors:
            self.print_to_console.emit(e)
        menu = QMenu(self)
        for key in sorted(templates, key=str.casefold):
            act = menu.addAction(key)
            act.triggered.connect(
                lambda checked=False, c=templates[key].content: self._insert_template_at(c, cursor))
        if not templates:
            menu.addAction("(No templates)").setEnabled(False)
        menu.exec(at if at is not None else self.viewport().mapToGlobal(self.cursorRect().bottomLeft()))

    def _drop_base_dir(self) -> str | None:
        """The folder a dropped file's path is written relative to: that of
        the FileTab holding this view (duck-typed: main_window imports this
        module), or None for a tab that names no file."""
        w = self.parentWidget()
        while w is not None and not hasattr(w, "resolve_near"):
            w = w.parentWidget()
        path = w and (w.file_path or w.resolve_near)
        return os.path.dirname(path) if path else None

    def insert_dropped_files(self, paths) -> bool:
        """Insert an import()/surface() line per droppable file in `paths`,
        above the cursor's line and at its indent. False if none was."""
        base = self._drop_base_dir()
        lines = [s for s in (statement_for(p, base) for p in paths) if s]
        if not lines or self.isReadOnly():
            return False
        cursor = self.textCursor()
        cursor.clearSelection()
        cursor.movePosition(QTextCursor.MoveOperation.StartOfBlock)
        text = cursor.block().text()
        indent = text[:len(text) - len(text.lstrip())]
        cursor.insertText("".join(f"{indent}{s}\n" for s in lines))
        self.setTextCursor(cursor)
        return True

    @staticmethod
    def _local_paths(source):
        return [u.toLocalFile() for u in source.urls() if u.isLocalFile()] if source.hasUrls() else []

    def canInsertFromMimeData(self, source):
        return (any(statement_for(p, None) for p in self._local_paths(source))
                or super().canInsertFromMimeData(source))

    def insertFromMimeData(self, source):
        # A drop lands here with the cursor already moved to the drop point;
        # a paste of files copied in Finder/Explorer does too.
        if not self.insert_dropped_files(self._local_paths(source)):
            super().insertFromMimeData(source)

    def _insert_template_at(self, content: str, cursor=None):
        if cursor is not None:
            self.setTextCursor(cursor)
        self.insert_template(content)

    def _unindent_lines(self):
        # Mirror of _indent_lines: back to the previous stop, so an off-grid
        # line snaps onto the grid rather than staying off it.
        self._reindent_lines(lambda w: self._prev_indent_stop(w) if w else 0)

    def _reindent_lines(self, stop):
        """Give every line the selection touches the indent `stop(width)`.

        An end of the selection at the start of a line stays there. Text
        inserted at a position carries the cursor past it, so a selection of
        whole lines used to lose their indent from its start at every Indent."""
        cursor = self.textCursor()
        doc = self.document()
        first, last = self._selected_block_range(cursor)
        pinned = {end: doc.findBlock(p).blockNumber()
                  for end, p in (("anchor", cursor.anchor()), ("pos", cursor.position()))
                  if p == doc.findBlock(p).position()}
        cursor.beginEditBlock()
        for bn in range(first, last + 1):
            block = doc.findBlockByNumber(bn)
            self._set_leading(block, stop(self._leading_width(block.text())))
        cursor.endEditBlock()
        anchor = (doc.findBlockByNumber(pinned["anchor"]).position()
                  if "anchor" in pinned else cursor.anchor())
        pos = doc.findBlockByNumber(pinned["pos"]).position() if "pos" in pinned else cursor.position()
        cursor.setPosition(anchor)
        cursor.setPosition(pos, QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(cursor)

    def _move_lines(self, delta):
        """Move the current line, or every line the selection touches, one
        line up (delta -1) or down (delta +1). Option-Up/Down, as VS Code.

        Done as a single replace_span over the affected lines rather than a
        delete plus an insert, so it lands on the app's undo stack as one
        step -- see replace_span. The lines move verbatim; nothing is
        re-indented, so a move is always exactly reversible by the opposite
        move.
        """
        doc = self.document()
        cursor = self.textCursor()
        first, last = self._selected_block_range(cursor)
        other = first - 1 if delta < 0 else last + 1
        if not 0 <= other < doc.blockCount():
            return  # already against the top or bottom of the document

        moving = "\n".join(doc.findBlockByNumber(bn).text()
                           for bn in range(first, last + 1))
        displaced = doc.findBlockByNumber(other).text()

        span_start = doc.findBlockByNumber(min(first, other)).position()
        end_block = doc.findBlockByNumber(max(last, other))
        # length() counts the block separator; stop before it so the newline
        # after the span survives and the block count cannot change.
        span_end = end_block.position() + end_block.length() - 1

        # Where the cursor sits within its line, to put it back on the same
        # text afterwards rather than at the same absolute offset.
        def offset_of(pos):
            block = doc.findBlock(pos)
            return block.blockNumber(), pos - block.position()

        anchor_bn, anchor_off = offset_of(cursor.anchor())
        pos_bn, pos_off = offset_of(cursor.position())

        self.replace_span(span_start, span_end,
                          moving + "\n" + displaced if delta < 0
                          else displaced + "\n" + moving)

        # Every line the selection touched shifted by exactly delta -- and
        # so did a selection end resting on the block just past the group,
        # which is why this applies to the raw block numbers rather than to
        # the clamped range.
        def restored(bn, off):
            block = doc.findBlockByNumber(min(max(bn + delta, 0), doc.blockCount() - 1))
            return block.position() + min(off, block.length() - 1)

        moved = QTextCursor(doc)
        moved.setPosition(restored(anchor_bn, anchor_off))
        moved.setPosition(restored(pos_bn, pos_off), QTextCursor.MoveMode.KeepAnchor)
        self.setTextCursor(moved)

    # ------------------------------------------------------------------
    # Code completion
    # ------------------------------------------------------------------

    _BUILTIN_KEYWORDS = {
        "module", "function", "if", "else", "for", "let",
        "each", "true", "false", "undef", "include", "use",
    }
    _BUILTIN_MODULES = {
        "cube", "sphere", "cylinder", "polyhedron",
        "translate", "rotate", "scale", "mirror", "multmatrix",
        "color", "hull", "minkowski", "resize", "offset",
        "union", "difference", "intersection",
        "echo", "assert", "children", "render", "profile_time",
        "export_as", "alpha_wrap", "circle", "square", "polygon", "text",
        "linear_extrude", "rotate_extrude", "roof", "surface",
        "projection", "import",
    }
    _BUILTIN_FUNCTIONS = {
        "abs", "sign", "ceil", "floor", "round", "sqrt", "ln", "log", "exp",
        "sin", "cos", "tan", "asin", "acos", "atan", "atan2",
        "max", "min", "pow", "norm", "cross", "rands",
        "concat", "len", "str", "chr", "ord",
        "is_undef", "is_bool", "is_num", "is_string", "is_list", "is_function",
        "is_object", "search", "lookup",
        "version", "version_num", "parent_module",
        "object", "textmetrics", "fontmetrics", "fragments", "render_module",
    }
    _BUILTIN_CONSTANTS = {"PI"}
    _BUILTIN_DOLLAR_VARS = {
        "$fn", "$fa", "$fs", "$t", "$children", "$parent_modules",
        "$vpt", "$vpr", "$vpd",
    }
    _BUILTIN_WORDS = sorted(
        _BUILTIN_KEYWORDS | _BUILTIN_MODULES | _BUILTIN_FUNCTIONS
        | _BUILTIN_CONSTANTS | _BUILTIN_DOLLAR_VARS
    )

    #: The whole language reference on one Wikibooks page, so a single URL
    #: plus `#name` reaches almost every builtin's own section -- no
    #: per-builtin page table to write or keep correct. A name with no
    #: matching heading (the type-test functions have none of their own)
    #: simply lands at the top of the right page, which is still an answer
    #: rather than "no definition found". See issue #525.
    OPENSCAD_MANUAL_URL = (
        "https://en.wikibooks.org/wiki/OpenSCAD_User_Manual/The_OpenSCAD_Language"
    )

    @classmethod
    def builtin_kind(cls, word: str) -> str | None:
        """What kind of builtin `word` is, or None if it is not one.

        The sets already exist for syntax highlighting, so "is this a
        builtin?" is a question the editor could always answer -- Go to
        Definition just never asked it, and reported a builtin as having no
        definition at all."""
        if word in cls._BUILTIN_MODULES:
            return "module"
        if word in cls._BUILTIN_FUNCTIONS:
            return "function"
        if word in cls._BUILTIN_KEYWORDS:
            return "keyword"
        if word in cls._BUILTIN_CONSTANTS:
            return "constant"
        if word in cls._BUILTIN_DOLLAR_VARS:
            return "special variable"
        return None

    @classmethod
    def openscad_manual_url(cls, word: str) -> str:
        """Manual URL for a builtin. `$`-names get the page without an
        anchor: Wikibooks mangles `$` in heading ids, and they are
        documented in prose under a shared section rather than one each."""
        if word.startswith("$"):
            return cls.OPENSCAD_MANUAL_URL
        return f"{cls.OPENSCAD_MANUAL_URL}#{word}"

    _BUILTIN_CALLABLES = _BUILTIN_MODULES | _BUILTIN_FUNCTIONS

    def _update_completer_words(self):
        words = sorted(set(self._BUILTIN_WORDS + self._user_names))
        self._completer_model.setStringList(words)

    def update_user_names(self, scope, parse_path: str | None = None):
        """For every view of the file; see _update_user_names_here."""
        for v in self.views:
            v._update_user_names_here(scope, parse_path)

    def _update_user_names_here(self, scope, parse_path: str | None = None):
        """Extract user-defined names from a root scope and refresh the completer.

        The scope is kept as well as mined: the argument hint (#517) needs
        it to find where a name was declared, since the completer's flat
        word list cannot say what a callable's parameters are.
        """
        self._scope = scope
        self._scope_parse_path = parse_path
        if scope is None:
            self._user_names = []
            self._user_callables = set()
            self._user_variables = set()
            self._update_completer_words()
            return
        by_attr = {}
        for attr in ('variables', 'functions', 'modules'):
            table = getattr(scope, attr, None)
            by_attr[attr] = set(table.keys()) if isinstance(table, dict) else set()
        names = by_attr['variables'] | by_attr['functions'] | by_attr['modules']
        self._user_names = [n for n in names if n not in self._BUILTIN_WORDS]
        self._user_callables = by_attr['functions'] | by_attr['modules']
        self._user_variables = by_attr['variables']
        self._update_completer_words()

    def _is_callable_completion(self, name: str) -> bool:
        """True if `name` is only known as a function/module — i.e. calling
        it with a trailing '(' isn't ambiguous with a same-named variable."""
        is_callable = name in self._BUILTIN_CALLABLES or name in self._user_callables
        is_variable = name in self._user_variables
        return is_callable and not is_variable

    def _word_before(self, pos_in_block: int, block_text: str) -> str:
        """The identifier ending at `pos_in_block`, ignoring spaces between
        it and the cursor -- `cuboid (` is as valid a call as `cuboid(`."""
        i = pos_in_block
        while i > 0 and block_text[i - 1].isspace():
            i -= 1
        end = i
        while i > 0 and (block_text[i - 1].isalnum() or block_text[i - 1] == '_'):
            i -= 1
        return block_text[i:end]

    def show_argument_hint(self):
        """Show the signature of the call just opened, if it is known, until
        the cursor leaves the call's parentheses, Escape, or focus moves.

        The feature request that prompted this (#517) valued it above
        completion itself: "to save me from having to view documentation on
        syntax", especially for long argument lists like `text()`. Silent
        when the name is unknown -- a tooltip that says "no idea" on every
        stray paren would be worse than none.

        A label of our own, not a QToolTip (#865): on macOS Qt hides a
        tooltip at the next keystroke, so it could never stay up while the
        arguments are typed, and any hover tooltip replaced it.
        """
        self._completer.popup().hide()      # the word is finished
        from belfryscad.window.signatures import signature_for

        cursor = self.textCursor()
        line = cursor.block().text()
        name = self._word_before(to_index(line, cursor.positionInBlock()) - 1, line)
        if not name:
            return
        sig = signature_for(name, getattr(self, "_scope", None),
                            live_text=self.toPlainText(),
                            live_origin=getattr(self, "_scope_parse_path", None))
        if not sig:
            return
        if self._arg_hint is None:
            self._arg_hint = QLabel(self.viewport())
            self._arg_hint.setObjectName("argumentHint")
            self._arg_hint.setPalette(QToolTip.palette())
            self._arg_hint.setAutoFillBackground(True)
            self._arg_hint.setFrameShape(QFrame.Shape.Box)
            self._arg_hint.setMargin(3)
            self._arg_hint.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self._arg_hint.setText(sig)
        self._arg_hint.adjustSize()
        self._arg_hint_open = QTextCursor(cursor)
        self._arg_hint_open.setPosition(cursor.position() - 1)
        self._place_arg_hint()
        self._arg_hint.show()

    def hide_argument_hint(self):
        self._arg_hint_open = None
        if self._arg_hint is not None:
            self._arg_hint.hide()

    def argument_hint_text(self) -> str | None:
        """The hint showing, or None."""
        return self._arg_hint.text() if self._arg_hint_open is not None else None

    def _track_arg_hint(self):
        """Hide the hint once the cursor is no longer inside its call: before
        the '(', or past the ')' that closes it -- typed, stepped over or
        clicked past. Brackets in strings count; a rare false close only
        hides a hint early."""
        mark = self._arg_hint_open
        if mark is None:
            return
        doc = self.document()
        start, pos = mark.position(), self.textCursor().position()
        if pos <= start or doc.characterAt(start) != "(":
            self.hide_argument_hint()
            return
        depth = 0
        for i in range(start + 1, pos):
            c = doc.characterAt(i)
            if c in "([{":
                depth += 1
            elif c in ")]}":
                depth -= 1
                if depth < 0:
                    self.hide_argument_hint()
                    return

    def _place_arg_hint(self):
        """Under the '(', kept inside the viewport; follows a scroll."""
        if self._arg_hint_open is None:
            return
        rect = self.cursorRect(self._arg_hint_open)
        x = max(0, min(rect.left(), self.viewport().width() - self._arg_hint.width()))
        self._arg_hint.move(x, rect.bottom() + 2)

    def _text_under_cursor(self) -> str:
        cursor = self.textCursor()
        block_text = cursor.block().text()
        pos = to_index(block_text, cursor.positionInBlock())
        start = pos
        while start > 0 and (block_text[start - 1].isalnum() or block_text[start - 1] == '_'):
            start -= 1
        if start > 0 and block_text[start - 1] == '$':
            start -= 1
        return block_text[start:pos]

    def _insert_completion(self, completion: str):
        prefix = self._text_under_cursor()
        cursor = self.textCursor()
        cursor.movePosition(cursor.MoveOperation.Left, cursor.MoveMode.KeepAnchor, len(prefix))
        opened = self._is_callable_completion(completion)
        if opened:
            completion += "("
        nxt = self.document().characterAt(cursor.selectionEnd())
        # The ')' typed '(' would get, by the same rule (#1023).
        closed = opened and self._auto_close and (not nxt or nxt.isspace() or nxt in "\0)]};,")
        cursor.insertText(completion + (")" if closed else ""))
        if closed:
            cursor.movePosition(QTextCursor.MoveOperation.Left)
            mark = QTextCursor(self.document())
            mark.setPosition(cursor.position())
            self._auto_closed.append(mark)
        self.setTextCursor(cursor)
        # Accepting a completion types the '(' for you, so it should hint
        # exactly as typing it by hand does -- otherwise the faster path is
        # the one that tells you less.
        if opened:
            self.show_argument_hint()

    def _update_completer_popup(self):
        prefix = self._text_under_cursor()
        if len(prefix) < 2:
            self._completer.popup().hide()
            return
        if prefix != self._completer.completionPrefix():
            self._completer.setCompletionPrefix(prefix)
            self._completer.popup().setCurrentIndex(
                self._completer.completionModel().index(0, 0))
        if self._completer.completionCount() == 0:
            self._completer.popup().hide()
            return
        if (self._completer.completionCount() == 1
                and self._completer.currentCompletion() == prefix):
            self._completer.popup().hide()
            return
        cr = self.cursorRect()
        cr.setWidth(self._completer.popup().sizeHintForColumn(0)
                     + self._completer.popup().verticalScrollBar().sizeHint().width())
        self._completer.complete(cr)

    # ------------------------------------------------------------------
    # Bookmarks
    # ------------------------------------------------------------------

    def bookmark_lines(self) -> list[int]:
        """Bookmarked lines, 0-indexed block numbers, ascending."""
        return self._bookmarks.lines()

    def toggle_bookmark(self, block_number: int | None = None):
        """Mark or unmark a line: `block_number` (0-indexed), or the cursor's."""
        if block_number is None:
            block_number = self.textCursor().blockNumber()
        for v in self.views:
            v._bookmarks.toggle(block_number)
            v._line_number_area.update()

    def jump_to_bookmark(self, forward: bool = True) -> bool:
        """Cursor to the next (or previous) bookmark, wrapping round the
        file and keeping its column where the line is long enough, as
        OpenSCAD does. False if there are none."""
        lines = self.bookmark_lines()
        if not lines:
            return False
        here = self.textCursor().blockNumber()
        if forward:
            target = next((n for n in lines if n > here), lines[0])
        else:
            target = next((n for n in reversed(lines) if n < here), lines[-1])
        block = self.document().findBlockByNumber(target)
        cursor = self.textCursor()
        cursor.setPosition(block.position() + min(cursor.positionInBlock(), block.length() - 1))
        self.setTextCursor(cursor)
        self.centerCursor()
        return True

    def _track_marks(self, position: int, removed: int, _added: int):
        whole = position == 0 and self._doc_chars > 1 and removed >= self._doc_chars - 1
        self._doc_chars = self.document().characterCount()
        self._bookmarks.document_changed(whole)
        if self._breakpoint_marks.document_changed(whole):
            # A running debug session is told, or it would stop on the line
            # the breakpoint USED to be on.
            self.breakpoints_changed.emit(self.breakpoint_lines())

    def breakpoint_lines(self) -> set[int]:
        """Lines with a breakpoint, 0-indexed block numbers."""
        return set(self._breakpoint_marks.lines())

    def toggle_breakpoint(self, block_number: int):
        for v in self.views:
            v._breakpoint_marks.toggle(block_number)
            v._line_number_area.update()
        self.breakpoints_changed.emit(self.breakpoint_lines())

    def scroll_to_line(self, line: int, margin: int = 5):
        """Scroll so that *line* (1-indexed) is visible with *margin* lines of context."""
        # findBlockByNumber, NOT findBlockByLineNumber: the latter counts
        # LAYOUT lines, so with word wrap on a long line occupies several and
        # every lookup below it lands on an earlier block -- the debugger
        # highlighting a blank line or a comment (#432). Blocks are source
        # lines whatever the wrapping.
        block = self.document().findBlockByNumber(line - 1)
        if not block.isValid():
            return
        cursor = self.textCursor()
        cursor.setPosition(block.position())
        self.setTextCursor(cursor)
        first_vis = self.firstVisibleBlock().blockNumber()
        visible = self.viewport().height() // self.fontMetrics().lineSpacing()
        last_vis = first_vis + visible - 1
        target = line - 1  # 0-indexed block number
        if target < first_vis + margin or target > last_vis - margin:
            scroll_to = max(0, target - margin)
            sb = self.verticalScrollBar()
            sb.setValue(scroll_to)

    # -- Wrapped lines -------------------------------------------------
    #
    # A wrapped line is shown the way OpenSCAD's editor shows one: the
    # continuation rows are indented, and a marker sits at the right edge of
    # every row that carries on below. Without both, a wrapped line reads as
    # two separate statements.
    #
    # The indent is NOT a block format. QPlainTextEdit's layout ignores
    # QTextBlockFormat's leftMargin and textIndent outright -- measured: the
    # first row and its continuations both report x=4.0 for every
    # combination of the two, while the same formats on a QTextEdit give 0.0
    # and 40.0. What does work is re-running the block's own QTextLayout with
    # our own line widths and positions. It has to happen AFTER Qt's own
    # pass, which is lazy: doing it from a QPlainTextDocumentLayout subclass'
    # documentChanged is too early and is simply discarded.

    #: Continuation rows come in this many indent units.
    _WRAP_INDENT_UNITS = 1

    def _wrapping(self) -> bool:
        return self.lineWrapMode() != QPlainTextEdit.LineWrapMode.NoWrap

    def _wrap_indent(self) -> float:
        return (QFontMetricsF(self.font()).horizontalAdvance(" ")
                * self._indent_size * self._WRAP_INDENT_UNITS)

    def _apply_wrap_indent(self):
        """Give every visible wrapped block a hanging indent.

        Only the blocks on screen, and only those not already right: a
        re-layout is the expensive part, and most paints change nothing.
        Widths come off the viewport, so this follows a resize with no
        extra plumbing.
        """
        indent = self._wrap_indent()
        # Qt lays out every row at x = documentMargin; starting ours at 0
        # left a wrapped block's first row that far left of every unwrapped
        # line.
        margin = self.document().documentMargin()
        width = self.viewport().width() - margin * 2
        if width <= indent + 20:
            return                      # too narrow to indent into
        bottom = self.viewport().height()
        offset = self.contentOffset()
        block = self.firstVisibleBlock()
        grew = False
        while block.isValid():
            if self.blockBoundingGeometry(block).translated(offset).top() > bottom:
                break
            layout = block.layout()
            count = layout.lineCount()
            if count > 1 and not self._already_indented(layout, indent, margin):
                layout.beginLayout()
                y = 0.0
                first = True
                while True:
                    line = layout.createLine()
                    if not line.isValid():
                        break
                    x = 0.0 if first else indent
                    line.setLineWidth(width - x)
                    line.setPosition(QPointF(margin + x, y))
                    y += line.height()
                    first = False
                layout.endLayout()
                # Narrower rows can mean more of them. The scrollbar's range
                # is the sum of every block's lineCount(), which Qt set from
                # its own layout, so tell it: left stale, the error adds up
                # line after line until the end of the file is out of reach
                # (#728).
                if layout.lineCount() != block.lineCount():
                    block.setLineCount(layout.lineCount())
                    grew = True
            block = block.next()
        if grew:
            doc_layout = self.document().documentLayout()
            doc_layout.documentSizeChanged.emit(doc_layout.documentSize())

    @staticmethod
    def _already_indented(layout, indent: float, margin: float) -> bool:
        for i in range(layout.lineCount()):
            want = margin + (0.0 if i == 0 else indent)
            if abs(layout.lineAt(i).x() - want) > 0.01:
                return False
        return True

    def paintEvent(self, event):
        if self._wrapping():
            # Before super(), so the text is drawn from the indented layout
            # rather than being moved under it.
            self._apply_wrap_indent()
        super().paintEvent(event)
        self._paint_trailing_spaces()
        if self._wrapping():
            self._paint_wrap_markers()

    def _paint_trailing_spaces(self):
        """A faint dot in every space that sits at the end of a line.

        Only trailing ones: marking every space turns the whole file into
        dot-matrix. Positions come from the text layout rather than from a
        character width, so this stays right if the font is ever not
        monospaced.
        """
        painter = QPainter(self.viewport())
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(whitespace_marker_color()))
        r = max(1, self.fontMetrics().height() // 8)
        offset = self.contentOffset()
        height = self.viewport().height()

        block = self.firstVisibleBlock()
        while block.isValid():
            top = self.blockBoundingGeometry(block).translated(offset).top()
            if top > height:
                break
            text = block.text()
            start = len(text.rstrip())
            if block.isVisible() and start < len(text):
                layout = block.layout()
                for i in range(start, len(text)):
                    if text[i] != " ":
                        continue        # a trailing TAB is the Tab key's business
                    line = layout.lineForTextPosition(i)
                    if not line.isValid():
                        continue
                    x = line.cursorToX(i)[0] if isinstance(line.cursorToX(i), tuple) \
                        else line.cursorToX(i)
                    y = top + line.y() + line.height() / 2
                    if 0 <= y <= height:
                        painter.drawEllipse(
                            QPointF(x + offset.x() + self.fontMetrics().horizontalAdvance(" ") / 2, y),
                            r, r)
            block = block.next()

    def _paint_wrap_markers(self):
        """A small hooked arrow at the right edge of every row that
        continues below -- every layout line of a block except its last."""
        painter = QPainter(self.viewport())
        painter.setPen(QColor(whitespace_marker_color()))
        right = self.viewport().width() - 2
        fm = self.fontMetrics()
        w = max(4, fm.horizontalAdvance("0") - 2)
        h = max(4, fm.height() // 3)

        block = self.firstVisibleBlock()
        offset = self.contentOffset()
        bottom_limit = self.viewport().height()
        while block.isValid():
            top = self.blockBoundingGeometry(block).translated(offset).top()
            if top > bottom_limit:
                break
            if block.isVisible():
                layout = block.layout()
                for i in range(layout.lineCount() - 1):   # not the last row
                    line = layout.lineAt(i)
                    y = top + line.y() + line.height() / 2
                    if 0 <= y <= bottom_limit:
                        x = right - w
                        # ⏎ : along the top, down, then a head pointing left.
                        painter.drawLine(int(x + w), int(y - h), int(x + w), int(y))
                        painter.drawLine(int(x), int(y), int(x + w), int(y))
                        painter.drawLine(int(x), int(y), int(x + h / 2), int(y - h / 2))
                        painter.drawLine(int(x), int(y), int(x + h / 2), int(y + h / 2))
            block = block.next()

    def set_execution_line(self, line: int):
        """Highlight the currently executing line (1-indexed)."""
        fmt = QTextCharFormat()
        fmt.setBackground(QColor(execution_line_color()))
        fmt.setProperty(QTextFormat.Property.FullWidthSelection, True)
        # findBlockByNumber, NOT findBlockByLineNumber: the latter counts
        # LAYOUT lines, so with word wrap on a long line occupies several and
        # every lookup below it lands on an earlier block -- the debugger
        # highlighting a blank line or a comment (#432). Blocks are source
        # lines whatever the wrapping.
        block = self.document().findBlockByNumber(line - 1)
        if not block.isValid():
            return
        sel = QTextEdit.ExtraSelection()
        sel.format = fmt
        sel.cursor = self.textCursor()
        sel.cursor.setPosition(block.position())
        sel.cursor.clearSelection()
        self._exec_selection = [sel]
        self._refresh_extra_selections()
        self.views.active.scroll_to_line(line)      # the others just show it

    def _keep_selection_visible(self):
        """The selection keeps its colour while another window has the
        focus -- a right-click menu, the Find bar, a dialog. Qt switches to
        the palette's inactive colour, which on Windows is nearly the
        background, so the selection seemed to vanish as the menu opened
        (#838). Only these two roles are set; the rest still follow the
        theme, and a theme switch calls this again."""
        pal = self.palette()
        for role in (QPalette.ColorRole.Highlight, QPalette.ColorRole.HighlightedText):
            pal.setColor(QPalette.ColorGroup.Inactive, role,
                         pal.color(QPalette.ColorGroup.Active, role))
        self.setPalette(pal)

    def _retheme(self):
        """Follow a light/dark switch.

        The gutter reads its colours as it paints, so it only needs a
        repaint. The execution-line highlight does not: its colour is baked
        into a QTextCharFormat held in `_exec_selection`, so that format is
        rewritten in place -- rather than re-running set_execution_line(),
        which would also scroll the view out from under the user.
        """
        self._keep_selection_visible()
        for sel in self._exec_selection:
            sel.format.setBackground(QColor(execution_line_color()))
        self._update_current_line()     # re-derives its band from the new theme
        self._line_number_area.update()

    def clear_execution_line(self):
        self._exec_selection = []
        self._refresh_extra_selections()

    def clear_selection(self):
        self._selection_extra = []
        self._refresh_extra_selections()

    _OPEN  = "([{"
    _CLOSE = ")]}"
    _MATCH = {"(": ")", "[": "]", "{": "}", ")": "(", "]": "[", "}": "{"}

    def _update_bracket_match(self):
        self._bracket_selections = []
        cur = self.textCursor()
        doc = self.document()
        text = doc.toPlainText()
        pos = to_index(text, cur.position())       # a Python index from here on

        # Cursor on either side of any bracket character; prefer the character before
        bracket_pos = None
        bracket_ch = None
        _all = self._OPEN + self._CLOSE
        if pos > 0 and text[pos - 1] in _all:
            bracket_pos, bracket_ch = pos - 1, text[pos - 1]
        elif pos < len(text) and text[pos] in _all:
            bracket_pos, bracket_ch = pos, text[pos]

        if bracket_pos is None:
            self._refresh_extra_selections()
            return

        # Find matching bracket by counting depth
        ch = bracket_ch
        match_ch = self._MATCH[ch]
        forward = ch in self._OPEN
        depth = 0
        match_pos = None
        i = bracket_pos
        step = 1 if forward else -1
        while 0 <= i < len(text):
            c = text[i]
            if c == ch:
                depth += 1
            elif c == match_ch:
                depth -= 1
                if depth == 0:
                    match_pos = i
                    break
            i += step

        fmt_ok = QTextCharFormat()
        fmt_ok.setBackground(QColor("#adceb7"))  # matched — green tint
        fmt_ok.setForeground(QColor("#102010"))
        fmt_err = QTextCharFormat()
        fmt_err.setBackground(QColor("#7a2020"))  # unmatched — red tint
        fmt_err.setForeground(QColor("#ffffff"))
        fmt = fmt_ok if match_pos is not None else fmt_err

        def make_sel(char_pos):
            sel = QTextEdit.ExtraSelection()
            sel.format = fmt
            c = QTextCursor(doc)
            c.setPosition(to_qt(text, char_pos))
            c.movePosition(QTextCursor.MoveOperation.NextCharacter, QTextCursor.MoveMode.KeepAnchor)
            sel.cursor = c
            return sel

        self._bracket_selections = [make_sel(bracket_pos)]
        if match_pos is not None:
            self._bracket_selections.append(make_sel(match_pos))
        self._refresh_extra_selections()

    def _refresh_extra_selections(self):
        # The current-line band first, then coverage: background tints every
        # other marker paints over.
        self.setExtraSelections(
            self._current_line_selection
            + self._coverage_selections + self._error_selections + self._selection_extra
            + self._find_selections + self._exec_selection + self._bracket_selections
        )
        self._share_highlights()

    def _share_highlights(self, force: bool = False):
        """Give every other view of the file this view's file-wide
        highlights, when they have changed (each is replaced, never edited
        in place, so identity says so)."""
        if len(self.views) < 2 or self.views.sharing:
            return
        refs = tuple(getattr(self, a) for a in _SHARED_HIGHLIGHTS)
        if not force and len(refs) == len(self._shared_refs) and all(
                a is b for a, b in zip(refs, self._shared_refs)):
            return
        self._shared_refs = refs
        self.views.sharing = True
        try:
            for v in self.views:
                if v is not self:
                    for a in _SHARED_HIGHLIGHTS:
                        setattr(v, a, v._rehome(getattr(self, a)))
                    v._shared_refs = tuple(getattr(v, a) for a in _SHARED_HIGHLIGHTS)
                    v._refresh_extra_selections()
        finally:
            self.views.sharing = False

    def _rehome(self, selections):
        """`selections` from another view, on this view's copy of the text."""
        end = self.document().characterCount() - 1
        out = []
        for s in selections:
            n = QTextEdit.ExtraSelection()
            n.format = s.format
            c = QTextCursor(self.document())
            c.setPosition(min(s.cursor.anchor(), end))
            c.setPosition(min(s.cursor.position(), end), QTextCursor.MoveMode.KeepAnchor)
            n.cursor = c
            out.append(n)
        return out

    def _reposition_find_bar(self):
        bar = self._find_bar
        if bar.isHidden():
            return
        bar_w = bar.sizeHint().width()
        bar_h = bar.sizeHint().height()
        avail = self.width() - self.line_number_area_width() - 6
        # Never below minimumSizeHint: squeezing past it does not shrink the
        # children, it overlaps them. Better to run off the right edge of a
        # very narrow editor than to draw the buttons on top of the field.
        width = max(bar.minimumSizeHint().width(), min(bar_w, avail))
        x = max(self.line_number_area_width() + 2, self.width() - width - 4)
        bar.setGeometry(x, 2, width, bar_h)

    def resizeEvent(self, event):
        super().resizeEvent(event)
        cr = self.contentsRect()
        self._line_number_area.setGeometry(
            QRect(cr.left(), cr.top(), self.line_number_area_width(), cr.height())
        )
        self._reposition_find_bar()
        self._reposition_scroll_overlays()

    def _reposition_scroll_overlays(self):
        """QPlainTextEdit's internal scroll optimization can shift the
        viewport's child widgets by the scroll delta as a side effect
        (Qt's QWidget::scroll() repositions children to keep them visually
        anchored) -- since _column_guide/_indent_guides each recompute
        their drawn line's x position fresh every paintEvent from
        cursorRect() (already scroll-adjusted), a widget whose own origin
        also drifted from that same scroll would double-apply the offset,
        drawing further from the true column each time you scroll. Forcing
        geometry back to (0, 0)-relative-to-viewport on every scroll (not
        just on resize) keeps both overlays anchored to the viewport
        itself rather than accumulating drift with it."""
        self._indent_guides.update_geometry()
        self._column_guide.update_geometry()

    def show_find(self, replace: bool = False):
        cursor = self.textCursor()
        if cursor.hasSelection():
            sel = cursor.selectedText()
            if ' ' not in sel:  # skip multi-line selections
                self._find_bar._find_input.setText(sel)
        if replace:
            self._find_bar.open_replace()
        else:
            self._find_bar.open_find()

    def set_debug_locals(self, locals_dict: dict | None):
        for v in self.views:
            v._debug_locals = locals_dict

    def contextMenuEvent(self, event):
        cursor = self.cursorForPosition(event.pos())
        cursor.select(QTextCursor.SelectionType.WordUnderCursor)
        word = cursor.selectedText()

        # Qt's WordUnderCursor excludes '$', so right-clicking '$fn' yields 'fn'.
        # Extend to include a leading '$' when one immediately precedes the word.
        if word and cursor.selectionStart() > 0:
            if self.document().characterAt(cursor.selectionStart() - 1) == '$':
                word = '$' + word

        menu = self.createStandardContextMenu()

        # First, where it is easiest to hit: what the user most likely
        # right-clicked an include for.
        target = self.include_target_at(event.pos())
        if target:
            first = menu.actions()[0] if menu.actions() else None
            open_act = QAction(f"Open \u201c{target}\u201d", menu)
            open_act.triggered.connect(lambda checked=False, t=target: self.open_include_requested.emit(t))
            menu.insertAction(first, open_act)
            if first is not None:
                menu.insertSeparator(first)

        # A read-only buffer silently loses half this menu -- Use Library,
        # Reflow Comment, Reformat Selection, Edit as... -- and nothing says
        # why. Say so, where the missing items would have been.
        if self.isReadOnly():
            menu.addSeparator()
            _ro = menu.addAction("Read Only Buffer")
            _ro.setEnabled(False)

        # Near the top, and not conditional on what is under the cursor:
        # everything below this point comes and goes with the word clicked,
        # so an item added at the end would sit in a different place each
        # time. Read-only tabs (library files) get nothing to insert with.
        if not self.isReadOnly():
            menu.addSeparator()
            use_act = QAction("Use Library…", self)
            use_act.triggered.connect(
                lambda checked=False: self.use_library_requested.emit())
            menu.addAction(use_act)
            tpl_act = QAction("Insert Template…", self)
            # At the click, and inserted where this menu acts (sel_cursor,
            # below); captured now, as the event is gone once the menu is.
            click_at = event.globalPos()
            tpl_act.triggered.connect(lambda checked=False: self.show_template_menu(
                at=click_at, cursor=QTextCursor(sel_cursor)))
            menu.addAction(tpl_act)

        # OpenSCAD's Fold/Unfold All, and Fold/Unfold for the block clicked
        # in (#928). Folding edits nothing, so read-only tabs get them too.
        menu.addSeparator()
        click_bn = self.cursorForPosition(event.pos()).blockNumber()
        fold_act = menu.addAction("Fold/Unfold", lambda: self.toggle_fold_at(click_bn))
        fold_act.setEnabled(self.fold_at(click_bn) is not None)
        menu.addAction("Fold/Unfold All", self.fold_all).setEnabled(bool(self._current_fold_regions()))

        # What the menu acts on is WHERE YOU CLICKED, not where the caret
        # happens to be. macOS moves the caret to a right-click and Windows
        # does not, so reading self.textCursor() looked right on one
        # platform and pointed at a different line on the other.
        click = self.cursorForPosition(event.pos())
        sel = self.textCursor()
        in_selection = (sel.hasSelection()
                        and sel.selectionStart() <= click.position() <= sel.selectionEnd())
        sel_cursor = sel if in_selection else click

        if not self.isReadOnly():
            _reflow = self._reflow_target(sel_cursor, use_selection=in_selection)
            if _reflow is not None:
                menu.addSeparator()
                _ract = QAction("Reflow Comment\u2026", self)
                _ract.triggered.connect(
                    lambda checked=False, r=_reflow: self._reflow_comment(*r))
                menu.addAction(_ract)

        if not self.isReadOnly() and in_selection:
            selected_text = sel_cursor.selectedText().replace(' ', '\n')
            from belfryscad.window.scad_format import can_format
            if can_format(selected_text):
                from belfryscad.window.scad_format import PROFILES
                menu.addSeparator()
                _s, _e = sel_cursor.selectionStart(), sel_cursor.selectionEnd()
                # One submenu, not a plain item beside it: the plain item ran
                # whichever profile a preference named, so the menu offered
                # the same reformat twice under two names (#502).
                as_menu = menu.addMenu("Reformat Selection")
                for _name in PROFILES:
                    _a = as_menu.addAction(_name)
                    _a.triggered.connect(
                        lambda checked=False, s=_s, e=_e, t=selected_text,
                        n=_name: self._reformat_selection(s, e, t, n))

        is_identifier = bool(word and re.match(r'^\$?[A-Za-z_][A-Za-z0-9_]*$', word))

        if is_identifier and self._debug_locals is not None and word in self._debug_locals:
            value = self._debug_locals[word]
            from belfryscad.window.debugger import _pretty_assignment, _fmt
            preview = _fmt(value)
            if len(preview) > 30:
                preview = preview[:30] + "…"
            name_act = QAction(f"Variable: {word}", self)
            name_act.setEnabled(False)
            preview_act = QAction(f"Value: {preview}", self)
            preview_act.setEnabled(False)
            first = menu.actions()[0] if menu.actions() else None
            menu.insertAction(first, preview_act)
            menu.insertAction(preview_act, name_act)
            menu.insertSeparator(first)
            menu.addSeparator()
            menu.addAction(
                f"Print '{word}' to Console",
                lambda v=value, n=word: self.print_value_to_console.emit(n, v)
            )
            from belfryscad.window.data_viewers import build_viewer_menu
            view_sub = QMenu(f"View '{word}' as...", self)
            build_viewer_menu(view_sub, word, value, self)
            if not view_sub.isEmpty():
                menu.addMenu(view_sub)

        if is_identifier:
            menu.addSeparator()
            kind = self.builtin_kind(word)
            if kind is not None:
                # A builtin has no .scad definition anywhere, so offering
                # "Go to Definition" for one promises a jump that cannot
                # happen. Name what it is and point at the manual instead.
                act = QAction(f"OpenSCAD Manual for {kind} '{word}'\u2026", self)
                act.triggered.connect(
                    lambda checked=False, w=word:
                        QDesktopServices.openUrl(QUrl(self.openscad_manual_url(w)))
                )
                menu.addAction(act)
            else:
                act = QAction(f"Go to Definition of '{word}'", self)
                act.triggered.connect(
                    lambda checked=False, w=word: self.go_to_definition_requested.emit(w)
                )
                menu.addAction(act)

            # Only worth offering where BOSL2 names are what is under the
            # cursor -- in a plain OpenSCAD script every identifier would
            # get a menu item that leads nowhere. Builtins are excluded for
            # the same reason: BOSL2 will never document cube() or is_num().
            if kind is None and re.search(r'^\s*(?:include|use)\s*<\s*BOSL2/',
                                          self.toPlainText(), re.M):
                doc_act = QAction(f"BOSL2 Documentation for '{word}'…", self)
                doc_act.triggered.connect(
                    lambda checked=False, w=word: self._open_bosl2_docs(w)
                )
                menu.addAction(doc_act)

            # Works from any use of the name, not just its declaration line
            # -- scan_parameters is keyed by name, same as Go to Definition
            # above, so right-clicking a reference is just as good as
            # right-clicking the assignment itself.
            from belfryscad.window.customizer import scan_parameters
            if not self.isReadOnly() and word in {p.name for p in scan_parameters(self.toPlainText())}:
                edit_act = QAction(f"Edit Parameter '{word}'…", self)
                edit_act.triggered.connect(
                    lambda checked=False, w=word: self.edit_parameter_requested.emit(w)
                )
                menu.addAction(edit_act)

        # Lexical "View as..."/"Edit as..." for a plain numeric literal under
        # the cursor — independent of debug session state, so these work even
        # when not debugging (unlike the debug-locals "View 'word' as..."
        # block above, which is keyed by identifier name).
        from belfryscad.window.data_viewers import (
            find_viewable_literals,
            find_editable_literals,
            find_empty_assignment,
            build_lexical_view_menu,
            build_editor_menu,
            build_new_literal_menu,
        )
        text = self.toPlainText()
        offset = to_index(text, click.position())   # the finders below index the Python text

        view_literals = find_viewable_literals(text, offset)
        edit_literals = find_editable_literals(text, offset) if not self.isReadOnly() else {}
        # A half-typed `foo =` has no literal to find, so this is the one
        # branch the two above can never cover: the editor produces the
        # value instead of editing one.
        new_assign = find_empty_assignment(text, offset) if not self.isReadOnly() else None

        if view_literals or edit_literals or not self.isReadOnly():
            last = menu.actions()[-1] if menu.actions() else None
            if last is not None and not last.isSeparator():
                menu.addSeparator()

        if not self.isReadOnly():
            from belfryscad.window.scad_format import find_value_span
            _vspan = find_value_span(text, offset)
            if _vspan is not None:
                if menu.actions() and not menu.actions()[-1].isSeparator():
                    menu.addSeparator()
                _act = menu.addAction("Adjust Value...")
                _act.triggered.connect(lambda _c=False, sp=_vspan: self.arm_value_nudge(sp))

        if view_literals:
            view_sub = QMenu("View as...", self)
            build_lexical_view_menu(view_sub, text, view_literals, self)
            if not view_sub.isEmpty():
                menu.addMenu(view_sub)

        if edit_literals:
            def on_commit(new_text, start, end):
                from belfryscad.window.scad_format import wrap_replacement
                new_text, s, e = wrap_replacement(
                    self.toPlainText(), start, end, new_text,
                    self.guide_width(), self._indent_size)
                self.replace_text(s, e, new_text)
                self.source_edited_externally.emit()

            edit_sub = QMenu("Edit as...", self)
            build_editor_menu(edit_sub, text, edit_literals, on_commit, self)
            if not edit_sub.isEmpty():
                menu.addMenu(edit_sub)

        # A computed top-level value turned into the literal it evaluates to,
        # so Edit as... can work on it (#932). MainWindow runs the script.
        if not self.isReadOnly():
            from belfryscad.window.scad_format import find_computed_assignment
            computed = find_computed_assignment(text, offset)
            if computed is not None:
                name = computed[0]
                if not menu.actions() or not menu.actions()[-1].isSeparator():
                    menu.addSeparator()
                menu.addAction(
                    f"Replace '{name}' with Its Value",
                    lambda c=computed: self.replace_with_value_requested.emit(*c))

        # A font= argument is a string in an argument position, not a
        # bracket literal, so it has its own finder and its own top-level
        # item -- "Edit as..." is for shapes.
        if not self.isReadOnly():
            from belfryscad.window.font_picker import (
                find_font_argument, find_preview_text, open_font_picker,
            )
            font_arg = find_font_argument(text, offset)
            if font_arg is not None:
                start, end, spec = font_arg
                preview = find_preview_text(text, offset)

                def on_font_commit(new_spec, start=start, end=end):
                    self.replace_text(start, end, '"' + new_spec.replace('"', '\\"') + '"')
                    self.source_edited_externally.emit()

                if not menu.actions() or not menu.actions()[-1].isSeparator():
                    menu.addSeparator()
                menu.addAction(
                    "Choose Font...",
                    lambda: open_font_picker(spec, preview, on_font_commit, self))

            # The same literals the hover swatch recognises, found the same
            # way: on the clicked line alone.
            from belfryscad.window.color_literals import find_color_literal
            block = click.block()
            line = block.text()
            color_hit = find_color_literal(line, to_index(line, click.positionInBlock()))
            if color_hit is not None:
                c_start = block.position() + to_qt(line, color_hit[0])
                c_end = block.position() + to_qt(line, color_hit[1])

                def choose_color(start=c_start, end=c_end,
                                 literal=line[color_hit[0]:color_hit[1]]):
                    # Select the literal, so a double-click in the Color
                    # List replaces it (#766).
                    cur = self.textCursor()
                    cur.setPosition(start)
                    cur.setPosition(end, QTextCursor.MoveMode.KeepAnchor)
                    self.setTextCursor(cur)
                    self.choose_color_requested.emit(literal)

                if not menu.actions() or not menu.actions()[-1].isSeparator():
                    menu.addSeparator()
                menu.addAction("Choose Color...", choose_color)

        if new_assign:
            name, indent, start, end = new_assign
            # The whole line is rewritten, so the name/spacing/`;` come out
            # consistent however the half-typed line was left.
            def on_new_commit(literal_text, name=name, indent=indent,
                              start=start, end=end):
                self.replace_text(start, end, f"{indent}{name} = {literal_text};")
                self.source_edited_externally.emit()
        elif not self.isReadOnly():
            name = ""
            # Anywhere else, the literal goes in where clicked (the editor
            # is read-only while the dialog is open, so the offset holds).
            def on_new_commit(literal_text, at=offset):
                self.replace_text(at, at, literal_text)
                self.source_edited_externally.emit()
        if not self.isReadOnly():
            add_sub = QMenu("New", self)
            build_new_literal_menu(add_sub, name, on_new_commit, self)
            menu.addMenu(add_sub)

        menu.addSeparator()
        menu.addAction("Split Editor &Right", lambda: self._request_split(Qt.Orientation.Horizontal))
        menu.addAction("Split Editor &Below", lambda: self._request_split(Qt.Orientation.Vertical))
        if self is not self.views[0]:
            menu.addAction("&Close Editor Split", self._request_close_split)

        menu.exec(event.globalPos())

    def _request_split(self, orientation):
        self.views.active = self
        self.split_requested.emit(orientation)

    def _request_close_split(self):
        self.views.active = self
        self.close_split_requested.emit()
