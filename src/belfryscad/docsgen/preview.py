"""Docs preview for one editor buffer.

Runs the same parser, the same validation and the same markdown generator a
full `--docsgen` build uses, but over unsaved editor text rather than a file
on disk, and writes its images to a cache directory instead of the project's
docs tree. Qt-free, so the GUI can call it from a worker thread.

Images land in ~/.cache/BelfrySCAD/docs-preview/<file>-<hash>/, which is
what makes repeat previews cheap: an example whose rendered bytes match the
cached copy is left alone, so only genuinely changed examples cost anything.
"""
from __future__ import annotations

import hashlib
import os
import re
import tempfile
import os.path
from dataclasses import dataclass, field
from pathlib import Path

from .unicode_math import render_math

CACHE_DIR = Path.home() / ".cache" / "BelfrySCAD" / "docs-preview"


@dataclass
class DocsPreview:
    """markdown, plus the directory its relative image links resolve
    against, plus everything the parser complained about."""
    markdown: str = ""
    base_dir: str = ""
    errors: list = field(default_factory=list)   # (file, line, msg, level)

    @property
    def has_errors(self) -> bool:
        from .errorlog import ErrorLog
        return any(level == ErrorLog.FAIL for _f, _l, _m, level in self.errors)


UNTITLED_NAME = "untitled.scad"


def planned_path(src_file: str, target_dir: str | None) -> str:
    """Where to preview `src_file` as if it lived: `target_dir` plus its own
    name, or `src_file` itself when no target is set.

    Everything a docs build takes from a file's location keys off this one
    path -- the .openscad_docsgen_rc above it (find_rc), the folder examples
    run in and resolve relative includes from, the library a checkout is
    taken for (libshim), the sibling files cross-file links resolve against,
    and where the live copy of the buffer goes (self_include). So a file can
    be written anywhere, or not saved at all, and still preview as it will
    once it is placed in its library. An unsaved buffer takes UNTITLED_NAME.
    """
    if not target_dir:
        return src_file
    return os.path.join(target_dir, os.path.basename(src_file) or UNTITLED_NAME)


def find_rc(src_file: str) -> str | None:
    """The nearest .openscad_docsgen_rc at or above src_file's directory.

    Upstream only ever looks in the current directory, because it is always
    run from the project root. The GUI is not, so the file being edited has
    to lead back to its project's settings -- the ProjectName, TargetProfile
    and ColorScheme in there are what make a preview look like the real
    published page.
    """
    from .parser import DocsGenParser
    d = Path(src_file).resolve().parent
    for folder in [d, *d.parents]:
        candidate = folder / DocsGenParser.RCFILE
        if candidate.is_file():
            return str(candidate)
    return None


def _cache_dir(src_file: str) -> str:
    digest = hashlib.sha256(str(Path(src_file).resolve()).encode()).hexdigest()[:12]
    return str(CACHE_DIR / f"{Path(src_file).stem}-{digest}")


def invalidate_cache(src_file: str) -> int:
    """Throw away every rendered image for `src_file`; returns how many.

    The cache key is the file's path, deliberately not its contents, so an
    image survives editing the script around it -- that is what makes
    click-to-render accumulate. The cost is that an Example whose code HAS
    changed keeps showing the old picture, and nothing else ever clears it.
    Refresh is the way out.
    """
    import shutil
    directory = Path(_cache_dir(src_file))
    count = len(list(directory.rglob("*.png"))) if directory.is_dir() else 0
    shutil.rmtree(directory, ignore_errors=True)
    return count


def invalidate_image(src_file: str, rel: str) -> bool:
    """Drop one rendered image from `src_file`'s cache. True if it was there.

    `invalidate_cache` above is the Refresh button's hammer -- it throws away
    every image for the file, and on a BOSL2-sized file re-rendering them all
    is minutes of work. This is the single-image version behind the Docs
    pane's "Re-render This Image", for the case where one Example's picture
    is stale: its code changed, or the renderer itself did (a translucency
    fix that changed every transparent render is what prompted this -- the
    cache is keyed by source path and content, so nothing about a renderer
    change invalidates it).
    """
    root = Path(_cache_dir(src_file)).resolve()
    # `rel` comes out of the rendered document, so treat it as untrusted and
    # refuse anything that resolves outside the cache directory.
    target = (root / rel).resolve()
    if root not in target.parents:
        return False
    try:
        target.unlink()
    except OSError:
        return False
    return True


def build_preview(source_text: str, src_file: str, gen_images: bool = True,
                   images=None, progress=None) -> DocsPreview:
    """Parse `source_text` as if it were `src_file`, and return its rendered
    docs plus every error and warning found along the way.

    `images` selects which Examples to render: None renders every one,
    an empty collection renders none, and a collection of image paths
    renders just those. Images already on disk from an earlier build are
    reused either way, so rendering one at a time accumulates.
    """
    from . import default_options
    from .errorlog import errorlog
    from .imagemanager import image_manager
    from .logmanager import log_manager
    from .parser import DocsGenParser, DocsGenException
    from .runner import runner

    docs_dir = _cache_dir(src_file)
    opts = default_options(docs_dir=docs_dir, quiet=True, gen_imgs=gen_images)

    # The rc file is read by DocsGenParser.__init__, so the path has to be in
    # place before construction -- hence a per-call subclass rather than an
    # instance attribute. A subclass also keeps this off the shared class,
    # which matters because the CLI uses the same parser in the same process.
    rc = find_rc(src_file)
    parser_cls = (type("PreviewParser", (DocsGenParser,), {"RCFILE": rc})
                  if rc else DocsGenParser)

    result = DocsPreview()
    errorlog.errlist.clear()
    errorlog.badfiles.clear()
    errorlog.has_errors = False
    image_manager.purge_requests()
    log_manager.purge_requests()

    # Examples resolve `include <...>` relative to the file being edited,
    # which the bare basename below cannot express.
    runner.src_dir_override = str(Path(src_file).resolve().parent)
    # An example that needs the documented file gets THIS text, not what is
    # saved on disk: the pane previews unsaved edits (#560, self_include.py).
    # Beside the source so its own relative includes resolve, and named with
    # the runner's temp prefix so an abandoned one is swept.
    from . import self_include
    from .runner import _TEMP_PREFIX
    fd, live = tempfile.mkstemp(suffix=".scad", prefix=_TEMP_PREFIX, dir=runner.src_dir_override)
    with os.fdopen(fd, "w") as f:
        f.write(source_text)
    self_include.live_copy = (os.path.basename(src_file), live)
    try:
        parser = parser_cls(opts)
        # The rc's own DocsDirectory would send images into the project's
        # real docs tree. A preview must never write there, and the rc is
        # re-read on every file parsed, so this has to be locked, not just
        # assigned.
        parser.opts.lock_docs_dir(docs_dir)

        # A bare basename, deliberately: blocks.py builds image paths from
        # this, and an absolute path would place them beside the source file
        # instead of inside the cache directory.
        name = os.path.basename(src_file)
        parser.parse_lines(source_text.splitlines(), line_num=0, src_file=name)

        if not parser.file_blocks:
            result.errors = list(errorlog.errlist)
            return result

        # Only inside a real docsgen project, and only after our own file is
        # parsed, so file_blocks[0] stays the one being previewed.
        if rc:
            _parse_siblings(parser, src_file, name)

        target = parser.opts.target
        fblock = parser.file_blocks[0]
        lines = target.postprocess(fblock.get_file_lines(parser, target))
        if gen_images and images != []:
            image_manager.process_requests(test_only=False, only=images, progress=progress)
        else:
            image_manager.purge_requests()

        result.markdown = "\n".join(lines)
        # Relative image links in the markdown are resolved against the
        # directory the generated .md file would have lived in.
        result.base_dir = os.path.dirname(os.path.join(docs_dir, name)) or docs_dir
    except DocsGenException as e:
        from .errorlog import ErrorLog
        errorlog.add_entry(os.path.basename(src_file), 0, str(e), ErrorLog.FAIL)
    finally:
        runner.src_dir_override = None
        self_include.live_copy = None
        try:
            os.unlink(live)
        except OSError:
            pass
        result.errors = list(errorlog.errlist)
        errorlog.errlist.clear()
        errorlog.badfiles.clear()
        errorlog.has_errors = False

    return result


def _parse_siblings(parser, src_file: str, skip_name: str):
    """Parse the other .scad files in the same folder, purely to populate the
    name table.

    Without this, every cross-file `See Also:` and `[link]()` in the file
    reports "Invalid Link" -- five false errors on a single BOSL2 file, which
    would make the pane's error list useless. A full docsgen run resolves
    them because it parses the whole library at once.

    Cheap enough to do on every preview: all 58 BOSL2 files parse in about
    0.2s, since no images or scripts are involved. Errors and output from
    the neighbours are discarded -- they are not what the user is editing.
    """
    import contextlib
    import io
    from .errorlog import errorlog
    from .logmanager import log_manager

    folder = Path(src_file).resolve().parent
    keep = list(errorlog.errlist)
    log_manager.enabled = False
    try:
        with contextlib.redirect_stderr(io.StringIO()):
            for path in sorted(folder.glob("*.scad")):
                if path.name == skip_name:
                    continue
                try:
                    parser.parse_file(str(path))
                except Exception:      # noqa: BLE001 -- a broken neighbour is not this file's problem
                    continue
    finally:
        log_manager.enabled = True
        errorlog.errlist[:] = keep
        errorlog.badfiles.clear()
        errorlog.has_errors = False


# The docsgen targets emit a small, closed set of raw HTML inside their
# markdown -- verified by scanning target_wiki.py, target_githubwiki.py and
# blocks.py for tags, not by guessing. Qt's markdown reader drops raw HTML
# silently, which would lose every example image, so each of these is turned
# back into the markdown equivalent Qt does understand.
#: Characters that start an inline-markup run inside an alt text. Qt's
#: markdown parser splits an image apart at each one and emits a COPY of the
#: image per fragment: an alt with one `code span` renders three times, two
#: spans five times, and bold or italics the same way.
#:
#: Backslash came first -- docsgen escapes underscores for GitHub, so an alt
#: read `ball\_bearing() Example 1` and every BOSL2 example image appeared
#: three times. Backticks are the same bug found again, in
#: distributors.scad, whose Figure alts say "Adaptive Children Using `$`
#: Variables": one code span, three copies of the figure.
#:
#: None of it is a loss. An alt text is a tooltip and a fallback, never
#: rendered when the image loads, so it wants to be plain text.
#: `_` is deliberately NOT in here: it is part of real names
#: (`vnf_vertex_array()`), and stripping it turned `ball\_bearing()` into
#: `ballbearing()`. Keeping it is also safe -- an underscore inside a word
#: is not emphasis in CommonMark. `*` has no such excuse: no OpenSCAD
#: identifier contains one, so it can only ever be bold/italic markup.
_ALT_MARKUP = str.maketrans("", "", "\\`*")


def _image_link(m):
    """`![alt](src)` with inline markdown stripped out of the alt text."""
    return "![{}]({})".format(m.group(1).translate(_ALT_MARKUP), m.group(2))


_HTML_FIXUPS = (
    # <img align="left" alt="cuboid() Example 1" src="images/x.png" width=...>
    (r'<img\b[^>]*?\balt="([^"]*)"[^>]*?\bsrc="([^"]*)"[^>]*>', _image_link),
    (r'<a\b[^>]*?\bhref="([^"]*)"[^>]*>(.*?)</a>', r'[\2](\1)'),
    (r'<code>(.*?)</code>', r'`\1`'),
    # <abbr>/<sup> carry mouseover help text that has nowhere to go in a
    # QTextBrowser; keep the visible label, drop the wrapper.
    (r'</?(?:abbr|sup)\b[^>]*>', ''),
    (r'<br\b[^>]*/?>', ''),
)


#: A markdown autolink -- `<https://example.com>`, `<mailto:x@y>`. Left
#: alone by the escaper below, since the angle brackets ARE the syntax.
_AUTOLINK = re.compile(r"<[a-zA-Z][a-zA-Z0-9+.-]*:[^<>\s]*>")


def escape_stray_angle_brackets(markdown: str) -> str:
    """`<` that is not markup becomes `&lt;`, so Qt shows it.

    QTextDocument.setMarkdown passes inline HTML straight through, so a
    literal `<size>` in prose is parsed as an unknown tag: it vanishes, and
    so does everything after it until a matching close that never comes. A
    BOSL2 Description saying "the vector <x,y,z>" lost the rest of its
    sentence.

    Runs AFTER `_HTML_FIXUPS`, which is what makes this safe -- the real
    HTML docsgen emits (`<img>`, `<a>`, `<code>`, `<br>`, `<abbr>`, `<sup>`)
    has already been rewritten as markdown by then, so whatever `<` is left
    is text the author typed. Code spans and fenced blocks are skipped
    because Qt already renders those literally, and autolinks because there
    the brackets are syntax.
    """
    out = []
    fenced = False
    for line in markdown.split("\n"):
        if line.lstrip().startswith("```"):
            fenced = not fenced
            out.append(line)
            continue
        if fenced or line.startswith("    "):
            out.append(line)          # fenced or indented code: verbatim
            continue
        parts = []
        for part in re.split(r"(`+[^`]*`+)", line):
            if part.startswith("`"):
                parts.append(part)
                continue
            kept = []
            pos = 0
            for m in _AUTOLINK.finditer(part):
                kept.append(part[pos:m.start()].replace("<", "&lt;"))
                kept.append(m.group(0))
                pos = m.end()
            kept.append(part[pos:].replace("<", "&lt;"))
            parts.append("".join(kept))
        out.append("".join(parts))
    return "\n".join(out)


#: A pipe-table's separator row: dashes, colons, pipes and spaces, nothing
#: else. What tells a table apart from an ordinary line that has a `|` in it.
_TABLE_SEPARATOR = re.compile(r"^[-:| ]*\|[-:| ]*$")


def _collapse_spaces_outside_code(line: str) -> str:
    """Runs of spaces down to one, and a no-break space into each empty
    cell, leaving code spans exactly as they are. Qt's markdown reader
    merges an empty cell into the one before it (#1220)."""
    return "".join(
        part if part.startswith("`")
        else re.sub(r"\|(?= *\|)", "| \u00a0 ", re.sub(r" {2,}", " ", part))
        for part in re.split(r"(`+[^`]*`+)", line)
    )


def collapse_table_spaces(markdown: str) -> str:
    """Squeeze runs of spaces inside tables to one, outside `code spans`.

    docsgen writes two spaces after a sentence and pads every cell out to a
    column, which is what makes the raw markdown readable. HTML collapses
    all of that; QTextDocument does not -- it is not an HTML layout and
    keeps every space it is given -- so the pane showed "the cube.  Default"
    and GitHub showed "the cube. Default".

    Only tables, because that is where the padding is, and only outside
    backticks, where spacing is the author's and has to survive.
    """
    lines = markdown.split("\n")
    out = list(lines)
    i, fenced = 0, False
    while i < len(lines):
        if lines[i].lstrip().startswith("```"):
            fenced = not fenced
        elif (not fenced and "|" in lines[i]
              and i + 1 < len(lines) and _TABLE_SEPARATOR.match(lines[i + 1])):
            while i < len(lines) and lines[i].strip():
                out[i] = _collapse_spaces_outside_code(lines[i])
                i += 1
            continue
        i += 1
    return "\n".join(out)


def markdown_for_qt(markdown: str) -> str:
    """The same markdown, rewritten so QTextDocument.setMarkdown renders it
    fully. Only display markup changes -- no content is added or removed."""
    import re
    out = markdown
    for pattern, replacement in _HTML_FIXUPS:
        out = re.sub(pattern, replacement, out, flags=re.S)
    # Pandoc-style fence attributes confuse Qt's info-string handling.
    out = out.replace("``` {.C linenos=True}", "```")
    # After the fixups, so real HTML has already become markdown.
    out = escape_stray_angle_brackets(out)
    out = render_math(out)
    return collapse_table_spaces(out.replace("&nbsp;", " "))
