"""Static OpenSCAD source scanner backing -d/--deps (Makefile dependency
file generation) and -m/--make (build missing files via a Makefile before
use). Mirrors real OpenSCAD's handle_dep()/write_deps() (src/handle_dep.cc)
-- verified against that upstream source directly, since --help's one-line
descriptions don't spell out the exact semantics: use/include only ever
register a dependency once the target is *found* (real OpenSCAD's lexer
gates handle_dep() on find_valid_path() already having succeeded), while
import()/surface()/*_extrude(file=...) register their target unconditionally,
found or not -- that asymmetry is *why* -m exists at all: a missing import()
target is exactly the case a Makefile rule can generate on demand before
evaluation needs it, whereas a missing use/include is just a plain error.

This is a best-effort regex scan, not a real parse -- openscad_cpp_evaluator's
C++ parser doesn't expose a list of files it touched. It strips // and /* */
comments, then looks for `use <...>`/`include <...>` (recursed into
transitively) and import()/surface()/linear_extrude(file=...)/
rotate_extrude(file=...) calls with a literal string filename. A filename
built from an expression rather than a literal string can't be seen by a
static scan and won't be tracked -- an accepted limitation, not a bug to
fix here.
"""

import re
import os
import shlex
import subprocess
import sys
from pathlib import Path

_USE_INCLUDE_RE = re.compile(r'\b(?:use|include)\s*<([^>]+)>')
_IMPORT_RE = re.compile(r'\b(?:import|surface)\s*\(\s*(?:file\s*=\s*)?"((?:[^"\\]|\\.)*)"')
_EXTRUDE_FILE_RE = re.compile(r'\b(?:linear_extrude|rotate_extrude)\s*\([^)]*?\bfile\s*=\s*"((?:[^"\\]|\\.)*)"')


def _strip_comments(text: str) -> str:
    text = re.sub(r'/\*.*?\*/', '', text, flags=re.DOTALL)
    return re.sub(r'//[^\n]*', '', text)


def user_library_dir() -> Path:
    """The user's own libraries folder, where the evaluator looks for
    `use <NAME/...>` (openscad_cpp_parser's userLibraryDir).

    On Windows, ASK where My Documents is, as the parser and OpenSCAD do:
    OneDrive's Known Folder Move relocates it to ~\\OneDrive\\Documents, and
    assuming ~\\Documents found no installed library there at all: not for
    -d, the libshim, or Automatic Reload's dependency watch (#770).
    """
    if sys.platform == "win32":
        import ctypes
        buf = ctypes.create_unicode_buffer(260)
        # CSIDL_PERSONAL, SHGFP_TYPE_CURRENT -- the parser's exact call.
        if ctypes.windll.shell32.SHGetFolderPathW(None, 5, None, 0, buf) == 0:
            return Path(buf.value) / "OpenSCAD" / "libraries"
    elif sys.platform.startswith("linux"):
        return Path.home() / ".local" / "share" / "OpenSCAD" / "libraries"
    return Path.home() / "Documents" / "OpenSCAD" / "libraries"


def _library_dirs() -> list[Path]:
    """Where a use/include is looked for when it is not next to its
    includer: OPENSCADPATH's entries, then the user's libraries folder.
    Same list, same order, as the parser's own librarySearchDirs -- which
    ADDS the default after OPENSCADPATH rather than replacing it.
    """
    env = os.environ.get("OPENSCADPATH", "")
    return [Path(part) for part in env.split(os.pathsep) if part] + [user_library_dir()]


def library_info(file_dir: Path | None = None) -> str:
    """Help ▸ Library Info: every folder `use <NAME/...>` searches, in
    order, and the libraries in each -- marking a library hidden by a copy
    of the same name in an earlier folder, since the first one found wins.
    Help ▸ Show Library Folder opens only the user's folder, so a stale
    copy on OPENSCADPATH was loaded with nothing saying so (BOSL2#2127).
    """
    env = [Path(p) for p in os.environ.get("OPENSCADPATH", "").split(os.pathsep) if p]
    dirs = ([(file_dir, "the current file's folder")] if file_dir else []) + \
        [(d, "OPENSCADPATH") for d in env] + [(user_library_dir(), "your library folder")]
    lines = ["Libraries are searched for in these folders, in this order.",
             "The first copy of a library found is the one used.", ""]
    if not env:
        lines[1:1] = ["OPENSCADPATH is not set."]
    # Windows paths and names ignore case; the same folder listed twice is
    # searched once.
    win = sys.platform == "win32"
    key = (lambda x: os.path.normcase(os.path.abspath(x))) if win else str
    fold = str.casefold if win else str
    once: dict[str, tuple[Path, str]] = {}
    for d, source in dirs:
        once.setdefault(key(d), (d, source))
    seen: dict[str, Path] = {}
    for i, (d, source) in enumerate(once.values(), 1):
        lines.append(f"{i}. {d}  ({source})")
        try:
            names = sorted(e.name for e in d.iterdir() if e.is_dir() and not e.name.startswith("."))
        except OSError:
            lines += ["     (does not exist)", ""]
            continue
        if not names:
            lines.append("     (no libraries)")
        for name in names:
            if fold(name) in seen:
                lines.append(f"     {name}  -- NOT USED: hidden by the copy in {seen[fold(name)]}")
            else:
                seen[fold(name)] = d
                lines.append(f"     {name}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def hidden_by(name: str) -> Path | None:
    """The OPENSCADPATH folder whose copy of library `name` would be used
    instead of one installed in the user's library folder, or None."""
    for part in os.environ.get("OPENSCADPATH", "").split(os.pathsep):
        if part and (Path(part) / name).is_dir():
            return Path(part)
    return None


def _resolve(target: str, base_dir: Path) -> Path | None:
    """Where `target` really lives, searched the way OpenSCAD searches.

    The directory of the file that wrote the statement comes first, and
    only then the library path -- a library of your own next to the model
    beats one of the same name installed system-wide, and a library file
    including its own sibling gets that sibling rather than something
    beside the top-level model.

    The library fallback was missing entirely, so `-d` on a script with
    `include <BOSL2/std.scad>` listed one dependency where the reference
    listed 33.
    """
    p = Path(target)
    if p.is_absolute():
        return p if p.is_file() else None
    candidate = base_dir / p
    if candidate.is_file():
        return candidate
    for d in _library_dirs():
        candidate = d / p
        if candidate.is_file():
            return candidate
    return None


def scan_dependencies(main_path: str, text: str | None = None) -> list[str]:
    """Every file real OpenSCAD's handle_dep() would have registered while
    parsing/evaluating main_path: the main file itself, every use/include
    target found (recursed into transitively), and every import()/surface()/
    *_extrude(file=...) literal target (included whether or not it exists
    yet). Order: first-encountered; duplicates removed.

    `text` stands in for main_path's contents -- an editor's unsaved buffer,
    which is what renders, so its new `include` counts before it is saved."""
    deps: list[str] = []
    seen: set[str] = set()

    def add(path_str: str):
        if path_str not in deps:
            deps.append(path_str)

    def visit(path: Path, text: str | None = None):
        key = str(path.resolve()) if path.exists() else str(path)
        if key in seen:
            return
        seen.add(key)
        add(str(path))
        if text is None:
            try:
                text = path.read_text(encoding='utf-8', errors='replace')
            except OSError:
                return
        stripped = _strip_comments(text)
        base_dir = path.parent

        for target in _USE_INCLUDE_RE.findall(stripped):
            resolved = _resolve(target, base_dir)
            if resolved is not None:
                visit(resolved)

        for target in _IMPORT_RE.findall(stripped) + _EXTRUDE_FILE_RE.findall(stripped):
            resolved = _resolve(target, base_dir)
            add(str(resolved) if resolved is not None else str(base_dir / target))

    visit(Path(main_path), text)
    return deps


def write_deps_file(deps_path: str, output_files: list[str], dependencies: list[str]) -> bool:
    """Real OpenSCAD's exact write_deps() format (src/handle_dep.cc):
    '<output1> <output2>: \\\n\t<dep1> \\\n\t<dep2> ...\n' -- a standard
    Makefile rule with backslash-continued, tab-indented dependency lines."""
    try:
        with open(deps_path, 'w', encoding='utf-8') as f:
            f.write(' '.join(output_files) + ':')
            for dep in dependencies:
                f.write(f' \\\n\t{dep}')
            f.write('\n')
    except OSError as e:
        print(f"belfryscad: can't open dependencies file {deps_path!r} for writing: {e}", file=sys.stderr)
        return False
    return True


def run_make_for_missing(main_path: str, make_cmd: str) -> None:
    """Before evaluation: if main_path doesn't exist, run `<make_cmd>
    <main_path>` (a shell command, matching real OpenSCAD's own
    system(make_cmd + " '" + path + "'") in handle_dep()) so a Makefile
    rule can produce it. Once main_path exists (whether it already did, or
    was just built), scan it for import()/surface()/*_extrude(file=...)
    targets and do the same for any of those that are still missing.
    Errors are reported but not fatal here -- if a file is still missing
    afterward, the subsequent parse/import fails on its own with a clear
    error, same as upstream."""
    def make(path_str: str):
        # shlex.quote is POSIX quoting -- single quotes. shell=True runs
        # cmd.exe on Windows, which does not treat ' as a quote character,
        # so the target arrived as "'C:\\path\\file.scad'", quotes and all,
        # and every make command there failed with EINVAL. cmd.exe does
        # honour double quotes, and so does sh, but only shlex.quote knows
        # how to escape a path safely for the latter.
        # The path can come from a script's import(): one starting with '-'
        # would be read as a make option (-f, --eval), so make it plainly a
        # path. Windows names cannot hold '"', the only way out of cmd.exe's
        # quotes; % and line breaks would still be read there, so refuse those.
        if path_str.startswith("-"):
            path_str = "./" + path_str
        if os.name == "nt" and any(c in path_str for c in '"%\r\n'):
            print(f"belfryscad: not running make for {path_str!r}: cmd.exe would read part of it",
                  file=sys.stderr)
            return
        quoted = f'"{path_str}"' if os.name == "nt" else shlex.quote(path_str)
        cmd = f"{make_cmd} {quoted}"
        result = subprocess.run(cmd, shell=True)
        if result.returncode != 0:
            print(f"belfryscad: {cmd!r}: exit status {result.returncode}", file=sys.stderr)

    if not Path(main_path).exists():
        make(main_path)

    if Path(main_path).is_file():
        for path_str in scan_dependencies(main_path):
            if path_str != main_path and not Path(path_str).exists():
                make(path_str)
