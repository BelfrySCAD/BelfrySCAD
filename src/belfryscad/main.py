import argparse
import locale
import os
import sys
import threading
import time
import setproctitle
from belfryscad.eval_stack import EVAL_STACK_BYTES


def _parse_args(argv):
    parser = argparse.ArgumentParser(prog="belfryscad", add_help=False)
    parser.add_argument("file", nargs="?")
    # The GUI opens each as its own tab, as OpenSCAD does; -o takes one.
    parser.add_argument("more_files", nargs="*", help=argparse.SUPPRESS)
    parser.add_argument("-o", "--output", metavar="FILE",
                         help="Render FILE headlessly and export to this path (.stl/.obj/.3mf/.ply/.wrl/.x3d/.csg/.step/.png; .step needs FreeCAD installed); "
                              "no GUI window opens")
    parser.add_argument("-D", dest="defines", action="append", default=[], metavar="var=value",
                         help="Override a top-level variable (repeatable). Only applies together with -o")
    parser.add_argument("-p", "--param-file", dest="param_file", metavar="FILE",
                         help="Customizer parameter set file (JSON, as saved by the GUI Customizer's "
                              "Save As.../Update). Requires -P. Only applies together with -o")
    parser.add_argument("-P", "--param-set", dest="param_set", metavar="NAME",
                         help="Name of the parameter set to apply from -p's FILE. -D overrides take "
                              "precedence over same-named preset values. Only applies together with -o")
    parser.add_argument("-d", "--deps", dest="deps_file", metavar="FILE",
                         help="Write a Makefile-style dependency rule to FILE, listing every use/include/"
                              "import() target found. Only applies together with -o")
    parser.add_argument("-m", "--make-cmd", dest="make_cmd", metavar="CMD",
                         help="Shell command run as 'CMD <path>' for the input file, or any import()/"
                              "surface()/*_extrude(file=...) target, that doesn't exist yet, before "
                              "evaluation. Only applies together with -o")
    parser.add_argument("--render", action="store_true",
                         help="For -o x.png: render rather than preview, as OpenSCAD's --render -- $preview "
                              "is false and # and %% objects are drawn as an export writes them. Mesh "
                              "exports are always a render. Without -o: render the file once it is open, "
                              "in the BelfrySCAD already running if there is one")
    parser.add_argument("--preview", action="store_true",
                         help="For -o x.png, the default: $preview is true and # and %% objects are shown, "
                              "as OpenSCAD's --preview. --preview=throwntogether also shows faces' backsides "
                              "(open surfaces, inverted normals), like --view backfaces. Without -o: preview "
                              "the file once it is open, in the BelfrySCAD already running if there is one")
    parser.add_argument("--animate", type=int, metavar="N",
                         help="Export N animated frames ($t = i/N) instead of a single render. "
                              "Only applies together with -o; frames are named {stem}{00000..N-1}{ext}")
    parser.add_argument("--animate_dir", metavar="DIR",
                         help="Write --animate frames to DIR instead of -o's own directory")
    parser.add_argument("-q", "--quiet", action="store_true",
                         help="Quiet mode -- don't print anything except errors. Only applies together with -o")
    parser.add_argument("--hardwarnings", action="store_true",
                         help="Stop on the first warning (treated as a fatal error). Only applies together with -o")
    parser.add_argument("--export-format", dest="export_format", metavar="FORMAT",
                         help="'asciistl' or 'binstl' -- overrides .stl export format (default binstl). "
                              "Only applies together with -o")
    parser.add_argument("--strict-commas", dest="strict_commas", action="store_true",
                         help="Reject a trailing comma in a call argument list or a let/for "
                              "assignment list, as OpenSCAD 2021.01 did -- cube(1,) and "
                              "let(x=1,), but not [2,4,] or module m(a,b,), which it accepted. "
                              "For checking a script against that version. Only applies "
                              "together with -o")
    parser.add_argument("--split-components", dest="split_components", action="store_true",
                         help="Give every disconnected piece its own object in the multi-object "
                              "formats (3mf, amf, obj, ply, wrl, x3d). Off by default, matching "
                              "OpenSCAD. Only applies together with -o")
    parser.add_argument("--pdf-paper-size", dest="pdf_paper_size", metavar="SIZE",
                         help="Paper size for .pdf output: a6, a5, a4 (default), a3, letter, "
                              "legal, tabloid. Only applies together with -o")
    parser.add_argument("--pdf-orientation", dest="pdf_orientation", metavar="NAME",
                         help="Page orientation for .pdf output: portrait (default), landscape, "
                              "or auto (landscape when the model is wider than tall). Only "
                              "applies together with -o")
    parser.add_argument("--pdf-no-scale", dest="pdf_no_scale", action="store_true",
                         help="Leave the ruler and its caption off a .pdf, drawing the model "
                              "alone. Only applies together with -o")
    parser.add_argument("--pdf-grid", dest="pdf_grid", action="store_true",
                         help="Draw a grid across a .pdf page. Only applies together with -o")
    parser.add_argument("--backend", metavar="NAME",
                         help="Accepted for OpenSCAD CLI compatibility -- must be 'Manifold' "
                              "(BelfrySCAD has no CGAL backend). Only applies together with -o")
    parser.add_argument("--summary", metavar="KEYS",
                         help="Comma-separated summary info to print after export: all, time, geometry, "
                              "bounding-box, area, camera (camera is .png-only). Only applies together with -o")
    parser.add_argument("--summary-file", dest="summary_file", metavar="FILE",
                         help="Write --summary as JSON to FILE ('-' for stdout) instead of printing it plainly")
    parser.add_argument("--imgsize", metavar="W,H", default="1024,768",
                         help="=width,height of exported .png (default 1024,768)")
    parser.add_argument("--camera", metavar="SPEC",
                         help="Camera for .png export: =tx,ty,tz,rx,ry,rz,dist or =eye_x,y,z,center_x,y,z")
    parser.add_argument("--autocenter", action="store_true", help="Center the camera on the object (.png only)")
    parser.add_argument("--viewall", action="store_true", help="Fit the camera to the whole object (.png only)")
    parser.add_argument("--projection", metavar="(o)rtho|(p)erspective", help="Camera projection for .png export")
    parser.add_argument("--view", metavar="OPTS",
                         help="Comma-separated: axes, backfaces, crosshairs, edges, "
                              "scales, wireframe (.png only). backfaces paints face "
                              "backsides magenta, which is how an open surface or a "
                              "non-manifold mesh shows up as one")
    parser.add_argument("--colorscheme", metavar="NAME", help="Color theme for .png export")
    parser.add_argument("--ai", metavar="PROMPT",
                        help="Send PROMPT to the AI chat once the window is "
                             "up, and echo the conversation to stdout "
                             "(implies --ai-echo). Needs a provider already "
                             "configured in Preferences")
    parser.add_argument("--ai-echo", dest="ai_echo", action="store_true",
                        help="Echo AI chat messages, tool calls and replies "
                             "to stdout as they happen")
    parser.add_argument("--no-save-prompts", dest="no_save_prompts",
                        action="store_true",
                        help="Never ask about unsaved changes when closing a "
                             "tab or quitting (for testing; edits are "
                             "discarded without asking)")
    parser.add_argument("--testing", action="store_true",
                        help="Testing mode: implies --no-save-prompts, and "
                             "throws away every settings change on exit "
                             "(preferences, recent files, window layout, AI "
                             "config) instead of persisting it. Current "
                             "settings are still read, so the app behaves "
                             "like the real install")
    parser.add_argument("--docsgen", action="store_true",
                        help="Generate openscad_docsgen documentation. Takes "
                             "over the rest of the command line; run "
                             "`belfryscad --docsgen -h` for its own options")
    parser.add_argument("--mdimggen", action="store_true",
                        help="Render the openscad code blocks in markdown "
                             "files to images. Takes over the rest of the "
                             "command line; run `belfryscad --mdimggen -h`")
    parser.add_argument("--test", action="store_true",
                        help="Run .scadtest files. Takes over the rest of "
                             "the command line; run `belfryscad --test -h` "
                             "(--test --coverage reports what the tests exercised)")
    parser.add_argument("-v", "--version", action="store_true", help="Print the version and exit")
    parser.add_argument("--info", action="store_true", help="Print build/environment information and exit")
    parser.add_argument("-h", "--help", action="store_true")
    # parse_known_args, not parse_args: GUI-launched app bundles can receive
    # OS-injected arguments unrelated to this app (e.g. macOS LaunchServices'
    # own -psn_... process serial number) -- match the pre-argparse loop's
    # own tolerance of anything it didn't recognize rather than erroring out.
    #
    # OpenSCAD's --preview/--render take a value only as `--preview=VALUE`;
    # a separate word after them is the next argument, often the input file.
    # So they are switches here, and the `=VALUE` is read off before parsing.
    argv = list(argv)
    throwntogether = "--preview=throwntogether" in argv
    argv = [a.split("=", 1)[0] if a.startswith(("--preview=", "--render=")) else a for a in argv]
    ns, _unknown = parser.parse_known_args(argv)
    ns.throwntogether = throwntogether
    if ns.help:
        parser.print_help()
        raise SystemExit(0)
    return ns


def _documents_dir():
    """The platform's real Documents folder, or None.

    Qt's DocumentsLocation rather than a hand-built ~/Documents: on Windows
    that resolves the actual FOLDERID_Documents known folder, which is
    routinely redirected into OneDrive, and guessing the path would miss
    it. Works before QApplication exists, which is where this runs.
    """
    from pathlib import Path
    from PySide6.QtCore import QStandardPaths
    loc = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DocumentsLocation)
    if not loc:
        return None
    d = Path(loc)
    return d if d.is_dir() else None


def _default_working_dir():
    """Where a GUI launch with no meaningful working directory should start.

    Measured, not assumed: an app launched from Finder has cwd "/"
    (confirmed with lsof against the running bundle), so "save it in the
    working directory" would offer the filesystem root.

    macOS and Windows -- first of these that exists:

        <Documents>/BelfrySCAD   -- ours, if the user keeps one
        <Documents>/OpenSCAD     -- the convention they likely already have
        <Documents>              -- see _documents_dir for how it is found

    Linux: $HOME. There is no dependable Documents convention there (XDG
    user dirs are optional and localised), so this does not invent one.

    Returns None if nothing suitable exists, in which case the caller
    leaves cwd alone rather than inventing a directory.
    """
    from pathlib import Path
    if sys.platform.startswith("linux"):
        home = Path.home()
        return home if home.is_dir() else None
    docs = _documents_dir()
    if docs is None:
        return None
    for candidate in (docs / "BelfrySCAD", docs / "OpenSCAD", docs):
        if candidate.is_dir():
            return candidate
    return None


def _adopt_working_dir():
    """chdir to _default_working_dir() when launched with no real cwd.

    Gated on cwd being the filesystem ROOT, which is what a Finder (or
    Launcher) start looks like and what a shell start never is -- running
    `belfryscad` from a real directory keeps that directory, so relative
    paths still mean what the user typed.

    GUI only. The headless CLI must keep its true cwd or a relative
    `-o out.stl` would land somewhere else entirely.
    """
    from pathlib import Path
    cwd = Path.cwd()
    if cwd != Path(cwd.anchor):
        return None
    target = _default_working_dir()
    if target is None:
        return None
    try:
        os.chdir(target)
    except OSError:
        return None
    return target


def _isolate_settings():
    """Send every settings read/write to a throwaway copy for `--testing`.

    See `belfryscad.settings` for why this cannot be done with Qt's own
    `QSettings.setDefaultFormat()` and needs the app's call sites to route
    through `app_settings()` instead.
    """
    import atexit
    import shutil
    import tempfile
    from belfryscad.settings import use_scratch_settings

    tmpdir = tempfile.mkdtemp(prefix="belfryscad-testing-")
    atexit.register(shutil.rmtree, tmpdir, ignore_errors=True)
    return use_scratch_settings(tmpdir)


#: How long a menu keeps an open submenu while the pointer may be heading
#: into it. Qt's own is 1 s, so going back up from Edit as... to View as...
#: in the editor's right-click menu held the wrong submenu open for up to a
#: second, depending on how the hand moved.
SUBMENU_SLOPPY_MS = 200


def _snappier_submenus(app):
    """Wrap the platform style to shorten that hold; nothing else changes."""
    from PySide6.QtWidgets import QProxyStyle, QStyle

    class _Style(QProxyStyle):
        def styleHint(self, hint, *args):
            if hint == QStyle.StyleHint.SH_Menu_SubMenuSloppyCloseTimeout:
                return SUBMENU_SLOPPY_MS
            return super().styleHint(hint, *args)

    app.setStyle(_Style(app.style().name()))


#: How long the displays must stay unchanged before windows are rebuilt:
#: a reconnect arrives as a burst of screen added/removed signals (#703).
REDRAW_SETTLE_MS = 2000


def _redraw_after_display_changes(app):
    """#703: on macOS, after the displays disconnect and reconnect, a window
    can go on drawing while nothing reaches the screen. Window > Redraw Window
    brings it back (confirmed by the reporter on macOS 27.2), so do that for
    every window once the screens stop changing."""
    if sys.platform != "darwin":
        return
    from PySide6.QtCore import QTimer
    from belfryscad.window.main_window import MainWindow

    def redraw():
        if not app.screens():
            return  # every display gone: wait for one to come back
        for w in app.topLevelWidgets():
            if isinstance(w, MainWindow) and w.isVisible() and not w.isMinimized():
                w._redraw_window()

    timer = QTimer(app, singleShot=True, interval=REDRAW_SETTLE_MS)
    timer.timeout.connect(redraw)
    for sig in (app.screenAdded, app.screenRemoved):
        sig.connect(lambda _screen: timer.start())
    return timer


def _run_gui(initial_files: list[str], no_save_prompts: bool = False,
             ai_echo: bool = False, ai_prompt: str | None = None,
             testing: bool = False, mode: str = ""):
    from PySide6.QtCore import QEvent, Signal
    from PySide6.QtGui import QSurfaceFormat
    from PySide6.QtWidgets import QApplication
    from belfryscad.window.main_window import MainWindow

    _adopt_working_dir()

    class BelfrySCADApp(QApplication):
        file_open_requested = Signal(str)

        def event(self, event):
            if event.type() == QEvent.Type.FileOpen:
                self.file_open_requested.emit(event.file())
                return True
            return super().event(event)

    fmt = QSurfaceFormat()
    fmt.setVersion(3, 3)
    fmt.setProfile(QSurfaceFormat.OpenGLContextProfile.CoreProfile)
    fmt.setDepthBufferSize(24)
    fmt.setSamples(4)
    QSurfaceFormat.setDefaultFormat(fmt)

    app = BelfrySCADApp(sys.argv)
    # Qt has just switched the process to the desktop's number format, and where
    # that writes 1.5 as "1,5" the parser would read 1.5 as 1.
    locale.setlocale(locale.LC_NUMERIC, "C")
    app.setApplicationName("BelfrySCAD")
    # Wayland's app_id: how the desktop finds our .desktop file, and with it
    # the name and icon in the dock and window switcher. Unset, Qt falls back
    # to the executable's name -- "python3" in a Flatpak. No effect elsewhere.
    app.setDesktopFileName("com.belfrydw.belfryscad")
    _snappier_submenus(app)
    _redraw_after_display_changes(app)
    if testing:
        # Before MainWindow, which reads settings while constructing itself.
        path = _isolate_settings()
        print(f"belfryscad: --testing: settings changes will be discarded "
              f"({path})", file=sys.stderr)
    files_to_open = [os.path.abspath(f) for f in initial_files
                     if f.endswith(".scad") and os.path.isfile(f)]
    # A double-click in a file manager is a second launch with a file on
    # its command line. Unless the preference says otherwise, hand the file
    # to the BelfrySCAD already running and leave, rather than open a whole
    # new window (#393). Never under --testing: a test launch must not
    # reach into the developer's real session.
    from belfryscad.settings import app_settings
    from belfryscad.single_instance import InstanceServer, hand_off
    single = app_settings().value("app/openInRunningInstance", True, type=bool) and not testing
    if single and files_to_open and hand_off(files_to_open, mode=mode):
        return 0
    window = MainWindow()
    # Reaches the escape hatch _confirm_unsaved already honours, so both
    # closing a tab and quitting stop prompting -- the two places it is
    # consulted.
    window.skip_unsaved_prompts = no_save_prompts
    if single:
        def _open_handed_off(paths, mode):
            for p in paths:
                window.open_file_by_path(p, mode=mode)
            window.raise_()
            window.activateWindow()
        instance_server = InstanceServer(parent=app)   # kept alive by `app`
        instance_server.paths_received.connect(_open_handed_off)
    if ai_echo or ai_prompt:
        _wire_ai_echo(window)
    app.file_open_requested.connect(window.open_file_by_path)
    # The Welcome window, when it shows, comes up INSTEAD of the main
    # window, which appears once it is dismissed or bypassed. Not under
    # --testing: its launches are scripted, and a test expects the window.
    reopened = (not files_to_open and not testing
                and app_settings().value("app/reopenFiles", False, type=bool)
                and window.restore_session())
    if not files_to_open and not reopened and not testing and app_settings().value("app/showWelcome", True, type=bool):
        window.show_welcome(startup=True)
    else:
        window.show()
    for path in files_to_open:
        window.open_file_by_path(path, mode=mode)
    if not testing:
        # Never under --testing: a test launch must not reach the network.
        from PySide6.QtCore import QTimer
        from belfryscad.window.update_check import check_at_startup
        QTimer.singleShot(3000, lambda: check_at_startup(window))
    if ai_prompt:
        from PySide6.QtCore import QTimer
        # After the event loop is up and any initial file has opened and
        # rendered, or the turn's context snapshot would describe an empty
        # window.
        QTimer.singleShot(1500, lambda: _send_ai_prompt(window, ai_prompt))
    _install_state_dump(app)
    _install_activation_repair(app, window)
    code = app.exec()
    # Skip normal interpreter finalization: its GC pass can crash inside
    # manifold3d's nanobind bindings if a background render thread was
    # recently active (see MainWindow.closeEvent). MainWindow.closeEvent
    # has already saved settings (with an explicit sync()) and released
    # geometry, so there's nothing left to clean up.
    hard_exit(code)


def hard_exit(code=0):
    """Exit now, running no cleanup at all. On Windows, os._exit is
    ExitProcess, which still runs every DLL's detach code after killing the
    other threads, and some 15% of the time a Qt/GL/evaluator DLL crashes
    there (0xC0000005) -- a crash on quit, and the flaky Windows CI tests.
    TerminateProcess skips it: 0 crashes in 40 runs where os._exit had 6."""
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes
        k32 = ctypes.windll.kernel32
        k32.GetCurrentProcess.restype = wintypes.HANDLE
        k32.TerminateProcess.argtypes = [wintypes.HANDLE, wintypes.UINT]
        k32.TerminateProcess(k32.GetCurrentProcess(), code & 0xFFFFFFFF)
    os._exit(code)


def _wire_ai_echo(window):
    """Mirror the AI conversation to stdout.

    The chat pane is a GUI widget, so watching what the model does normally
    means reading it on screen. This makes a run scriptable: launch, send a
    prompt, read the tool calls and the reply from a terminal or a log.
    """
    pane = getattr(window, "_ai_chat_pane", None)
    if pane is None:
        return

    def echo(kind, text):
        label = {"user": "you", "tool": "tool", "assistant": "ai",
                 "error": "error", "proposal": "proposed"}.get(kind, kind)
        for line in str(text).splitlines() or [""]:
            print(f"[{label}] {line}", flush=True)
        if kind in ("assistant", "error"):
            print(flush=True)

    pane.echo = echo


def _send_ai_prompt(window, prompt: str):
    """Send one prompt to the AI chat, as if typed into the pane."""
    pane = getattr(window, "_ai_chat_pane", None)
    if pane is None:
        print("[error] the AI chat pane is not available", flush=True)
        return
    dock = getattr(window, "_ai_chat_dock", None)
    if dock is not None:
        dock.show()
        dock.raise_()
    pane.send_requested.emit(prompt)


def _belfryscad_version() -> str:
    from belfryscad.versions import package_version
    return package_version("belfryscad")


def _print_info():
    import platform
    print(f"BelfrySCAD {_belfryscad_version()}")
    print(f"Python {platform.python_version()} ({platform.platform()})")
    from belfryscad.versions import duplicate_installs, package_version
    for pkg in ("PySide6-Essentials", "moderngl", "openscad_cpp_evaluator", "manifold3d", "numpy"):
        print(f"{pkg} {package_version(pkg, default='not installed')}")
    # Said out loud rather than silently resolved: two of these side by side
    # means an installer left the old one behind, and that is worth knowing
    # before anything else in a bug report is believed (#411).
    for pkg in ("belfryscad", "openscad_cpp_evaluator"):
        others = duplicate_installs(pkg)
        if others:
            print(f"WARNING: {len(others)} installs of {pkg} are visible at once "
                  f"({', '.join(others)}); the newest is the one running. "
                  f"Uninstall the older entries.")


#: Where an unexplained exit leaves its explanation. Next to the docs
#: preview cache, which already lives here.
CRASH_LOG = "~/.cache/BelfrySCAD/crash.log"

#: Kept alive for the process's lifetime -- faulthandler writes to this file
#: descriptor from a signal handler, so it must not be closed or collected.
_crash_stream = None
#: Held for the process lifetime so the stream stays open; see _ensure_streams.
_null_stream = None


def _ensure_streams():
    """Give the process usable stdout/stderr even when it was given none.

    A windowed launch -- Finder, or the .app bundle -- leaves `sys.stdout`
    and `sys.stderr` as None. `print(..., file=sys.stderr)` tolerates that
    (it just goes nowhere), but a bare `sys.stderr.flush()` raises
    AttributeError, and openscad_docsgen's vendored modules flush after
    every message they print. `errorlog.add_entry` does it for EVERY
    documentation error, so the Docs pane died with

        AttributeError: 'NoneType' object has no attribute 'flush'

    exactly when it had a real error to report -- and the error itself, the
    thing the user needed, was lost with it (issue #364). Thirteen flush
    calls across errorlog/parser/blocks/filehashes/mdimggen are reachable
    from a preview; all of them are fixed by there being a stream at all.

    Fixed here rather than in those modules because they are vendored from
    openscad_docsgen and kept byte-identical on purpose -- that is what
    makes the Docs pane's verdict the same verdict a real docs build gives
    (docs/docsgen.md).

    os.devnull rather than io.StringIO: it is a real file with a real
    fileno(), so anything that inspects the stream or hands it to a
    subprocess still works, and nothing accumulates in memory over a long
    session. Only ever installed over a None -- a terminal launch, and every
    CLI mode, keeps the streams it was given.
    """
    global _null_stream
    if sys.stdout is not None and sys.stderr is not None:
        return
    try:
        _null_stream = open(os.devnull, "w")
    except OSError:
        return          # never let this be the thing that stops a launch
    if sys.stdout is None:
        sys.stdout = _null_stream
    if sys.stderr is None:
        sys.stderr = _null_stream


def _install_crash_log():
    """Record why the app died, wherever it was launched from.

    A GUI has nowhere to print a traceback: launched from Finder there is
    no terminal, and an unhandled exception inside a Qt slot takes the
    process down with it. Without this a crash leaves nothing behind at
    all -- no macOS crash report either, since the process exits rather
    than faulting -- and the only evidence is the user saying it vanished.

    Appends, so a crash that only happens every so often is still there
    after the next few clean runs.
    """
    global _crash_stream
    import datetime
    import faulthandler
    import traceback

    path = os.path.expanduser(CRASH_LOG)
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        _crash_stream = open(path, "a", buffering=1)
    except OSError:
        return          # never let logging be the thing that stops a launch
    _crash_stream.write(
        f"\n=== {datetime.datetime.now().isoformat(timespec='seconds')} "
        f"BelfrySCAD {_belfryscad_version()} pid {os.getpid()} "
        f"argv={sys.argv[1:]} ===\n")
    # Native faults (SIGSEGV/SIGABRT from Qt, Manifold or the evaluator)
    # print a C-level stack; Python-level ones need the hook below.
    faulthandler.enable(_crash_stream)

    prior = sys.excepthook

    def hook(exc_type, exc, tb):
        traceback.print_exception(exc_type, exc, tb, file=_crash_stream)
        prior(exc_type, exc, tb)

    sys.excepthook = hook


def _describe_animation(win) -> list[str]:
    """Animation playback state for one main window, for a stuck animation
    (#1038). A frame waits while anything is in `_render_jobs`, so a job
    that never leaves it stops playback while F5/F6 still work."""
    pane = win._animate_pane
    timer = getattr(pane, "_timer", None)
    jobs = list(getattr(win, "_render_jobs", []))
    running = sum(1 for *_, t in jobs if t.isRunning())
    return [f"animation: playing={getattr(pane, '_playing', '?')} "
            f"dumping={getattr(pane, '_dumping', '?')} "
            f"pending_advance={getattr(pane, '_pending_advance', '?')!r} "
            f"timer_active={timer.isActive() if timer is not None else '?'} "
            f"step={getattr(pane, '_step', '?')}/{getattr(pane, '_steps', '?')}",
            f"  render_jobs={len(jobs)} running={running} "
            f"render_id={getattr(win, '_render_id', '?')}"]


def _describe_qt_state(app) -> str:
    """What Qt thinks is in front: the modal, popup, focus and every
    visible top-level window. Answers "why does the window ignore input"."""
    def name(w):
        if w is None:
            return "None"
        g = w.geometry()
        screen = w.screen().name() if w.screen() else "?"
        handle = w.windowHandle()
        # A window Qt believes is occluded is never painted again until
        # macOS says otherwise -- input then lands, but nothing shows it.
        exposed = handle.isExposed() if handle is not None else "?"
        return (f"{type(w).__name__} {w.objectName()!r} {w.windowTitle()!r} "
                f"modality={w.windowModality().name} visible={w.isVisible()} exposed={exposed} "
                f"minimized={w.isMinimized()} geom=({g.x()},{g.y()} {g.width()}x{g.height()}) "
                f"screen={screen}")
    lines = [f"applicationState={app.applicationState().name}",
             f"activeModalWidget={name(app.activeModalWidget())}",
             f"activePopupWidget={name(app.activePopupWidget())}",
             f"activeWindow={name(app.activeWindow())}",
             f"focusWidget={name(app.focusWidget())}",
             "visible top-level windows:"]
    lines += [f"  {name(w)}" for w in app.topLevelWidgets() if w.isVisible()]
    # Input to a window Qt thinks a modal blocks is dropped before any event
    # filter sees it, so a stray modal QWindow -- hidden, or not a widget,
    # and so missing above -- would look exactly like input never arriving.
    # So would a grab left behind by a widget (#703).
    from PySide6.QtWidgets import QWidget
    modal = app.modalWindow()
    lines.append(f"modalWindow={'None' if modal is None else repr(modal.title()) + ' ' + type(modal).__name__}")
    lines.append(f"mouseGrabber={name(QWidget.mouseGrabber())}")
    lines.append(f"keyboardGrabber={name(QWidget.keyboardGrabber())}")
    lines.append(f"mouseButtons={app.mouseButtons().value} overrideCursor={app.overrideCursor() is not None}")
    lines.append("all top-level QWindows:")
    lines += [f"  {type(w).__name__} {w.title()!r} visible={w.isVisible()} exposed={w.isExposed()} "
              f"modality={w.modality().name} active={w.isActive()}" for w in app.topLevelWindows()]
    lines.append("screens: " + ", ".join(
        f"{s.name()} ({s.geometry().x()},{s.geometry().y()} "
        f"{s.geometry().width()}x{s.geometry().height()})" for s in app.screens()))
    log = getattr(app, "_state_log", None)
    if log is not None:
        lines.append("recent input events:")
        lines += [f"  {e}" for e in log.inputs] or ["  none"]
        lines.append(f"last pointer move: {log.last_move or 'none'}")
        lines.append("recent window events:")
        lines += [f"  {e}" for e in log.events]
        lines.append("display changes:")
        lines += [f"  {e}" for e in log.displays] or ["  none"]
        import datetime
        lines.append("drawing (count, last):")
        lines += [f"  {key}: {n}, {datetime.datetime.fromtimestamp(t).isoformat(timespec='seconds')}"
                  for key, (n, t) in sorted(log.paints.items())] or ["  none"]
    from belfryscad.window.viewport import PAINT_ERRORS
    lines.append(f"3D view drawing errors: {len(PAINT_ERRORS) or 'none'}")
    for text, (count, first, last) in PAINT_ERRORS.items():
        lines.append(f"  {count}x, first {first}, last {last}:")
        lines += [f"    {t}" for t in text.rstrip().splitlines()]
    for w in app.topLevelWidgets():
        if hasattr(w, "_animate_pane"):
            try:
                lines += _describe_animation(w)
            except Exception as e:      # a dump must never fail over this
                lines.append(f"animation: unavailable ({type(e).__name__}: {e})")
    if sys.platform == "darwin":
        lines += _describe_macos_state()
    return "\n".join(lines) + "\n"


def _objc_runtime():
    """Just enough of the Objective-C runtime, through ctypes, to read
    AppKit's state: PyObjC is not a dependency. Each objc_msgSend use is
    called through a prototype of the method's own signature (arm64 passes
    variadic arguments differently)."""
    import ctypes
    import ctypes.util
    import types
    from ctypes import CFUNCTYPE, c_bool, c_char_p, c_double, c_long, c_ulong, c_void_p
    objc = ctypes.CDLL(ctypes.util.find_library("objc"))
    objc.objc_getClass.restype = c_void_p
    objc.objc_getClass.argtypes = [c_char_p]
    objc.sel_registerName.restype = c_void_p
    objc.sel_registerName.argtypes = [c_char_p]
    addr = ctypes.cast(objc.objc_msgSend, c_void_p).value
    rt = types.SimpleNamespace(
        obj=CFUNCTYPE(c_void_p, c_void_p, c_void_p)(addr),
        obj_at=CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_ulong)(addr),
        obj_for=CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_void_p)(addr),
        obj_str=CFUNCTYPE(c_void_p, c_void_p, c_void_p, c_char_p)(addr),
        send_bool=CFUNCTYPE(None, c_void_p, c_void_p, c_bool)(addr),
        flag=CFUNCTYPE(c_bool, c_void_p, c_void_p)(addr),
        num=CFUNCTYPE(c_long, c_void_p, c_void_p)(addr),
        dbl=CFUNCTYPE(c_double, c_void_p, c_void_p)(addr),
        cstr=CFUNCTYPE(c_char_p, c_void_p, c_void_p)(addr),
        cls=lambda name: objc.objc_getClass(name.encode()),
        sel=lambda name: objc.sel_registerName(name.encode()))

    def text(nsstring):
        if not nsstring:
            return "nil"
        raw = rt.cstr(nsstring, rt.sel("UTF8String"))
        return repr(raw.decode("utf-8", "replace")) if raw else "?"
    rt.text = text
    rt.nsstr = lambda s: rt.obj_str(rt.cls("NSString"), rt.sel("stringWithUTF8String:"), s.encode())
    return rt


def _frontmost_app(rt) -> str:
    """The app macOS has in front, by name and pid: who took the focus."""
    ws = rt.obj(rt.cls("NSWorkspace"), rt.sel("sharedWorkspace"))
    front = rt.obj(ws, rt.sel("frontmostApplication"))
    if not front:
        return "nil"
    return f"{rt.text(rt.obj(front, rt.sel('localizedName')))} pid={rt.num(front, rt.sel('processIdentifier'))}"


def _windows_above(rt, window_number: int) -> list:
    """Other on-screen windows stacked above ours that overlap it, from the
    window server: a window whose click never reaches us, though nothing of
    ours ignores the mouse, may be landing on one of these instead. Owner
    and bounds only -- window titles need Screen Recording permission."""
    import ctypes
    from ctypes import c_uint32, c_void_p
    cg = ctypes.CDLL("/System/Library/Frameworks/CoreGraphics.framework/CoreGraphics")
    cg.CGWindowListCopyWindowInfo.restype = c_void_p
    cg.CGWindowListCopyWindowInfo.argtypes = [c_uint32, c_uint32]
    cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))
    cf.CFRelease.argtypes = [c_void_p]
    key = {k: rt.nsstr(k) for k in ("kCGWindowOwnerName", "kCGWindowOwnerPID", "kCGWindowLayer",
                                     "kCGWindowAlpha", "kCGWindowBounds", "X", "Y", "Width", "Height")}

    def get(d, k):
        return rt.obj_for(d, rt.sel("objectForKey:"), key[k])

    def rect(d):
        b = get(d, "kCGWindowBounds")
        return tuple(rt.dbl(get(b, k), rt.sel("doubleValue")) for k in ("X", "Y", "Width", "Height"))

    def entries(option):
        arr = cg.CGWindowListCopyWindowInfo(option, window_number)
        if not arr:
            return []
        out = [rt.obj_at(arr, rt.sel("objectAtIndex:"), i) for i in range(rt.num(arr, rt.sel("count")))]
        return arr, out

    own = entries(8)            # kCGWindowListOptionIncludingWindow
    if not own or not own[1]:
        return ["  windows above ours: our window is not on screen"]
    ox, oy, ow, oh = rect(own[1][0])
    cf.CFRelease(own[0])
    above = entries(2 | 16)     # OnScreenAboveWindow | ExcludeDesktopElements
    lines = []
    for d in (above[1] if above else []):
        x, y, w, h = rect(d)
        if x < ox + ow and ox < x + w and y < oy + oh and oy < y + h:
            lines.append(f"    {rt.text(get(d, 'kCGWindowOwnerName'))} "
                         f"pid={rt.num(get(d, 'kCGWindowOwnerPID'), rt.sel('longValue'))} "
                         f"layer={rt.num(get(d, 'kCGWindowLayer'), rt.sel('longValue'))} "
                         f"alpha={rt.dbl(get(d, 'kCGWindowAlpha'), rt.sel('doubleValue')):.2f} "
                         f"bounds=({x:.0f},{y:.0f} {w:.0f}x{h:.0f})")
    if above:
        cf.CFRelease(above[0])
    return [f"  windows above ours that overlap it ({len(lines)}):"] + (lines or ["    none"])


def _describe_macos_state() -> list:
    """What AppKit thinks, beneath Qt. Two #703 dumps ended on a click in
    the 3D view, then the app never became active again although its loop
    still ran and Qt saw no modal or grab. A third (1.91.3) ruled out a
    native tracking loop and a window ignoring the mouse, so this also says
    which app is in front and which other windows sit over ours."""
    import ctypes
    import ctypes.util
    from ctypes import c_void_p
    try:
        rt = _objc_runtime()
        sel, obj, flag, num, text = rt.sel, rt.obj, rt.flag, rt.num, rt.text
        cf = ctypes.CDLL(ctypes.util.find_library("CoreFoundation"))

        def window(w):
            if not w:
                return "nil"
            return (f"{text(obj(w, sel('title')))} visible={flag(w, sel('isVisible'))} "
                    f"key={flag(w, sel('isKeyWindow'))} main={flag(w, sel('isMainWindow'))} "
                    f"ignoresMouse={flag(w, sel('ignoresMouseEvents'))} "
                    f"level={num(w, sel('level'))} occlusion={num(w, sel('occlusionState'))}")

        ns_app = obj(rt.cls("NSApplication"), sel("sharedApplication"))
        cf.CFRunLoopGetMain.restype = c_void_p
        cf.CFRunLoopCopyCurrentMode.restype = c_void_p
        cf.CFRunLoopCopyCurrentMode.argtypes = [c_void_p]
        cf.CFRelease.argtypes = [c_void_p]
        mode = cf.CFRunLoopCopyCurrentMode(cf.CFRunLoopGetMain())
        mode_name = text(mode)      # a CFString is toll-free an NSString
        if mode:
            cf.CFRelease(mode)
        event = obj(ns_app, sel("currentEvent"))
        lines = ["AppKit:",
                 f"  isActive={flag(ns_app, sel('isActive'))} isRunning={flag(ns_app, sel('isRunning'))}",
                 f"  frontmost app={_frontmost_app(rt)}",
                 f"  main run loop mode={mode_name}",
                 f"  currentEvent type={num(event, sel('type')) if event else 'nil'}",
                 f"  modalWindow={window(obj(ns_app, sel('modalWindow')))}",
                 f"  keyWindow={window(obj(ns_app, sel('keyWindow')))}",
                 "  windows:"]
        windows = obj(ns_app, sel("windows"))
        main = None
        for i in range(num(windows, sel("count")) if windows else 0):
            w = rt.obj_at(windows, sel("objectAtIndex:"), i)
            if flag(w, sel("isVisible")):
                lines.append(f"    {window(w)}")
                main = main or w
        if main:
            try:
                lines += _windows_above(rt, num(main, sel("windowNumber")))
            except Exception as e:     # noqa: BLE001
                lines.append(f"  windows above ours: unavailable ({type(e).__name__}: {e})")
        return lines
    except Exception as e:     # a diagnostic must never be what fails
        return [f"AppKit: unavailable ({type(e).__name__}: {e})"]


class _StateLog:
    """Recent input events and exposure/activation changes, for the
    SIGUSR1 dump: whether a frozen window is not getting input, or is
    getting it and no longer drawing it (#703). Releases are logged as
    well as presses, so a press whose release never arrived shows."""
    def __init__(self, app):
        import collections
        from PySide6.QtCore import QEvent, QObject
        T = QEvent.Type
        inputs = {T.MouseButtonPress, T.MouseButtonRelease, T.MouseButtonDblClick,
                  T.KeyPress, T.KeyRelease, T.Wheel, T.ContextMenu, T.NativeGesture}
        mouse = {T.MouseButtonPress, T.MouseButtonRelease, T.MouseButtonDblClick}
        changes = {T.Expose, T.ApplicationStateChange, T.WindowActivate,
                   T.WindowDeactivate, T.Show, T.Hide}
        from PySide6.QtCore import QTimer
        self.inputs = collections.deque(maxlen=20)
        self.events = collections.deque(maxlen=40)
        # Display changes, kept apart: a freeze follows a reconnect hours
        # earlier, and the steps tried once frozen push it out of `events`.
        self.displays = collections.deque(maxlen=20)
        # Drawing, as [count, last time.time()]: per window, each flush of
        # its widgets to the screen (UpdateRequest); and the 3D view's own
        # paints. Says whether a frozen window is still being drawn (#703).
        self.paints = {}
        # Pointer moves are too many to list; the last one says whether
        # macOS still delivers anything at all to a window taking no input.
        self.last_move = None
        log = self
        # Once a burst of display changes settles, which screen each window
        # ended up on: the 27.2 freezes follow a display reconnect.
        self._screens_timer = QTimer(singleShot=True, interval=500)
        self._screens_timer.timeout.connect(self.note_window_screens)

        class Filter(QObject):
            def eventFilter(self, obj, event):
                t = event.type()
                if t == T.UpdateRequest or t == T.Paint:
                    # Per paint, so nothing but a lookup and two stores.
                    key = (f"window {obj.title()!r}" if obj.isWindowType() else
                           "3D view" if type(obj).__name__ == "Viewport" else None)
                    if key is not None:
                        rec = log.paints.get(key)
                        if rec is None:
                            log.paints[key] = [1, time.time()]
                        else:
                            rec[0] += 1
                            rec[1] = time.time()
                elif t == T.MouseMove and obj.isWindowType():
                    # At the QWindow: a widget only sees moves with tracking on.
                    log.last_move = f"{_now()} on {type(obj).__name__} {obj.title()!r}"
                elif t in inputs and not obj.isWindowType():
                    # Logged at the widget, not again at its QWindow.
                    # Never the key itself: this lands in the crash log,
                    # and keys typed are the user's text.
                    detail = (f" {event.button().name}" if t in mouse else
                              f" {event.gestureType().name}" if t == T.NativeGesture else "")
                    log.inputs.append(f"{_now()} {t.name}{detail} on {type(obj).__name__}")
                elif t in changes and obj.isWindowType():
                    extra = f" exposed={obj.isExposed()}" if t == T.Expose else ""
                    log.events.append(f"{_now()} {t.name} {type(obj).__name__} "
                                      f"{obj.title()!r}{extra}")
                elif t == T.ApplicationStateChange and obj is app:
                    state = app.applicationState().name
                    log.events.append(f"{_now()} {state}")
                    if sys.platform == "darwin" and state == "ApplicationInactive":
                        # Which app took the focus, read once macOS has
                        # caught up. Nothing in the dump could say so later.
                        QTimer.singleShot(250, log.note_frontmost)
                return False
        self._filter = Filter()
        app.installEventFilter(self._filter)
        for sig, what in ((app.screenAdded, "screen added"), (app.screenRemoved, "screen removed")):
            sig.connect(lambda s, what=what: (log.events.append(f"{_now()} {what}: {s.name()}"),
                                              log.displays.append(f"{_now()} {what}: {s.name()}"),
                                              log._screens_timer.start()))

    def note_window_screens(self):
        from PySide6.QtGui import QGuiApplication
        for w in QGuiApplication.topLevelWindows():
            if w.isVisible():
                screen = w.screen()
                line = (f"{_now()}   {w.title()!r} on {screen.name() if screen else None} "
                        f"dpr={w.devicePixelRatio():g}")
                self.events.append(line)
                self.displays.append(line)

    def note_frontmost(self):
        try:
            self.events.append(f"{_now()}   frontmost app now {_frontmost_app(_objc_runtime())}")
        except Exception as e:     # noqa: BLE001 -- a diagnostic must never be what fails
            self.events.append(f"{_now()}   frontmost app unavailable ({type(e).__name__})")


def _now() -> str:
    import datetime
    return datetime.datetime.now().isoformat(timespec="seconds")


def write_state_dump(app, title: str = "SIGUSR1 state dump") -> str | None:
    """Write Qt's window/modal state, the animation state and every Python
    thread's stack to stderr and the crash log. Returns the crash log's
    path, or None if there is no crash log to point a reporter at."""
    import datetime
    import faulthandler
    head = f"\n=== {title} {datetime.datetime.now().isoformat(timespec='seconds')} ===\n"
    text = head + _describe_qt_state(app)
    for stream in (sys.stderr, _crash_stream):
        if stream is not None:
            stream.write(text)
            stream.flush()
            try:
                faulthandler.dump_traceback(stream, all_threads=True)
            except (OSError, ValueError, AttributeError):
                pass    # e.g. stderr is os.devnull's wrapper without a usable fileno
    return os.path.expanduser(CRASH_LOG) if _crash_stream is not None else None


def _install_state_dump(app):
    """`kill -USR1 <pid>` writes the state dump (write_state_dump) -- for a
    window that stops taking input with nothing in the sample to say why
    (#703). Windows has no SIGUSR1; there Help > Write Diagnostic Report
    is the only trigger, so the event log is kept everywhere."""
    app._state_log = _StateLog(app)
    import signal
    if not hasattr(signal, "SIGUSR1"):
        return          # Windows
    from PySide6.QtCore import QTimer

    signal.signal(signal.SIGUSR1, lambda *_: write_state_dump(app))
    # A Python signal handler only runs when Python code does; an idle Qt
    # loop runs none, so tick once a second to let it through.
    app._state_dump_tick = QTimer(app)
    app._state_dump_tick.timeout.connect(lambda: None)
    app._state_dump_tick.start(1000)


def _install_activation_repair(app, window):
    """Re-activate BelfrySCAD when macOS has it in front but it never heard
    so (#703). Every frozen-window dump ends the same way: the app went
    inactive, and then no input or activation reached it again, though its
    loop ran and its menu bar still worked -- which needs macOS to have it
    frontmost. Checked once a second, and only acted on once that has
    lasted 2 s, once per episode; each repair writes the state dump first,
    so a report says whether this is what happened."""
    if sys.platform != "darwin":
        return
    from PySide6.QtCore import Qt, QTimer
    try:
        rt = _objc_runtime()
        ns_app = rt.obj(rt.cls("NSApplication"), rt.sel("sharedApplication"))
        ws = rt.obj(rt.cls("NSWorkspace"), rt.sel("sharedWorkspace"))
    except Exception:     # noqa: BLE001 -- a repair must never be what fails
        return
    pid = os.getpid()
    seconds = [0]

    def check():
        try:
            front = rt.obj(ws, rt.sel("frontmostApplication"))
            ours = bool(front) and rt.num(front, rt.sel("processIdentifier")) == pid
            ns_active = rt.flag(ns_app, rt.sel("isActive"))
            qt_active = app.applicationState() == Qt.ApplicationState.ApplicationActive
            if not ours or (ns_active and qt_active):
                seconds[0] = 0
                return
            seconds[0] += 1
            if seconds[0] != 2:
                return
            text = (f"\n=== activation repair {_now()}: frontmost but "
                    f"isActive={ns_active} qtActive={qt_active} ===\n" + _describe_qt_state(app))
            for stream in (sys.stderr, _crash_stream):
                if stream is not None:
                    stream.write(text)
                    stream.flush()
            rt.send_bool(ns_app, rt.sel("activateIgnoringOtherApps:"), True)
            window.raise_()
            window.activateWindow()
        except Exception:     # noqa: BLE001
            pass

    app._activation_repair = QTimer(app)
    app._activation_repair.timeout.connect(check)
    app._activation_repair.start(1000)


#: The GUI's process name. Batch modes get their own suffixed name below,
#: so `pkill -x BelfrySCAD` reaches the window and nothing else. Every name
#: still starts with "BelfrySCAD", so `pgrep -f BelfrySCAD` still finds
#: them all when that is what you want.
PROC_NAME = "BelfrySCAD"


def _proc_name(argv) -> str:
    """What to call this process, by the job it is about to do.

    All of these used to be plain "BelfrySCAD", which made a batch job
    indistinguishable from the window in `ps`: a `pkill -f BelfrySCAD`
    aimed at a stuck GUI would also kill a docs build halfway through,
    leaving its temp script behind (see docsgen.runner's sweep).
    """
    if "--docsgen" in argv:
        return PROC_NAME + "-docsgen"
    if "--mdimggen" in argv:
        return PROC_NAME + "-mdimggen"
    if "--test" in argv:
        return PROC_NAME + "-test"
    if "-o" in argv or "--output" in argv or any(a.startswith("--output=") for a in argv):
        return PROC_NAME + "-headless"
    return PROC_NAME


def main():
    setproctitle.setproctitle(_proc_name(sys.argv[1:]))
    sys.setrecursionlimit(10000)
    # Python threads too (debugger, scadtest), as QThreads get it in theirs.
    threading.stack_size(EVAL_STACK_BYTES)
    # Before the crash log, which writes to a stream of its own but whose
    # excepthook chains to the prior one -- and before anything that prints.
    _ensure_streams()
    _install_crash_log()

    # --docsgen swallows the whole remaining command line rather than going
    # through _parse_args: it is a separate tool with its own option set,
    # and several of its flags (-D, -p, -P, -d, -m, -q, -v) mean different
    # things here. Everything after --docsgen belongs to it.
    if "--docsgen" in sys.argv[1:]:
        idx = sys.argv.index("--docsgen")
        from belfryscad import docsgen
        raise SystemExit(docsgen.main(sys.argv[idx + 1:]))
    if "--mdimggen" in sys.argv[1:]:
        idx = sys.argv.index("--mdimggen")
        from belfryscad.docsgen import mdimggen
        raise SystemExit(mdimggen.main(sys.argv[idx + 1:]))
    if "--test" in sys.argv[1:]:
        idx = sys.argv.index("--test")
        from belfryscad import scadtest
        raise SystemExit(scadtest.main(sys.argv[idx + 1:]))
    if "--coverage" in sys.argv[1:]:
        # Removed: coverage of a single run is what the GUI's Design > Render
        # with Coverage already paints onto the source. Say so rather than
        # falling through -- an unknown argument is TOLERATED here (see
        # _parse_args) so this would otherwise open the GUI on the .scad file
        # and look like the flag had silently stopped working.
        print("belfryscad: --coverage now only applies to --test; use "
              "`belfryscad --test --coverage`.\n"
              "  In the GUI, use Design > Run Tests… and tick Collect coverage.",
              file=sys.stderr)
        raise SystemExit(2)

    args = _parse_args(sys.argv[1:])

    if args.version:
        print(f"BelfrySCAD {_belfryscad_version()}")
        raise SystemExit(0)
    if args.info:
        _print_info()
        raise SystemExit(0)

    if args.output:
        # Headless export: deliberately never imports PySide6/creates a
        # QApplication for mesh output (no display or GPU needed -- see
        # belfryscad.headless/belfryscad.exporters). .png output is the one
        # exception: it genuinely needs Qt (QImage/QPainter for axis-label
        # textures) and an offscreen GL context -- see
        # belfryscad.headless_render's own module doc comment.
        if not args.file:
            print("belfryscad: -o/--output requires an input .scad file", file=sys.stderr)
            raise SystemExit(1)
        if args.more_files:
            print("belfryscad: -o/--output takes one input file; got "
                  f"{1 + len(args.more_files)}", file=sys.stderr)
            raise SystemExit(1)

        if args.param_file or args.param_set:
            if not (args.param_file and args.param_set):
                print("belfryscad: -p and -P must be used together", file=sys.stderr)
                raise SystemExit(1)
            # scad_literals, not window.customizer -- headless export never
            # imports PySide6 (see this branch's own comment above).
            from belfryscad.scad_literals import load_presets, format_value
            presets = load_presets(args.param_file)
            if args.param_set not in presets:
                available = ", ".join(sorted(presets)) or "(none found)"
                print(f"belfryscad: -P {args.param_set!r}: not found in {args.param_file!r} "
                      f"(available: {available})", file=sys.stderr)
                raise SystemExit(1)
            # Preset values first, then explicit -D overrides -- both are
            # appended-prelude top-level assignments, and OpenSCAD's
            # declarative last-assignment-wins semantics (see
            # belfryscad.headless._prepare_source) makes -D win ties, matching
            # real OpenSCAD's "-D overrides Customizer" precedence.
            preset_defines = [f"{k}={format_value(v)}" for k, v in presets[args.param_set].items()]
            args.defines = preset_defines + args.defines

        if args.make_cmd:
            from belfryscad.scad_deps import run_make_for_missing
            run_make_for_missing(args.file, args.make_cmd)

        common = dict(defines=args.defines, quiet=args.quiet, hard_warnings=args.hardwarnings,
                      backend=args.backend, strict_commas=args.strict_commas)
        if args.output.lower().endswith(".png"):
            png_common = dict(
                common, imgsize=args.imgsize, camera=args.camera, autocenter=args.autocenter,
                viewall=args.viewall, projection=args.projection, view=args.view, colorscheme=args.colorscheme,
                preview=not args.render, show_backfaces=args.throwntogether,
            )
            if args.animate is not None:
                from belfryscad.headless_render import render_png_animation
                code = render_png_animation(
                    args.file, args.output, args.animate, animate_dir=args.animate_dir, **png_common)
            else:
                from belfryscad.headless_render import render_png
                code = render_png(args.file, args.output, summary=args.summary,
                                   summary_file=args.summary_file, **png_common)
        else:
            pdf_options = {"design-filename": os.path.basename(args.file)}
            if args.pdf_paper_size:
                pdf_options["paper-size"] = args.pdf_paper_size
            if args.pdf_orientation:
                pdf_options["orientation"] = args.pdf_orientation
            if args.pdf_no_scale:
                pdf_options["show-scale"] = False
            if args.pdf_grid:
                pdf_options["show-grid"] = True
            # A .pov scene takes --camera as its camera, so the render frames
            # what `-o x.png` with the same --camera would; without one the
            # model is framed from its bounding box.
            from belfryscad.exporters import pov_camera
            from belfryscad.headless_render import viewport_params_from_camera
            mesh_common = dict(common, export_format=args.export_format,
                                split_components=args.split_components,
                                pdf_options=pdf_options,
                                pov_camera=pov_camera(viewport_params_from_camera(args.camera)))
            if args.animate is not None:
                from belfryscad.headless import render_and_export_animation
                code = render_and_export_animation(
                    args.file, args.output, args.animate, animate_dir=args.animate_dir, **mesh_common)
            else:
                from belfryscad.headless import render_and_export
                code = render_and_export(
                    args.file, args.output, summary=args.summary, summary_file=args.summary_file, **mesh_common)

        if args.deps_file:
            # Static, source-scan-derived -- doesn't need a successful
            # render, and real OpenSCAD writes deps regardless of whether
            # the render itself succeeded (src/openscad.cc calls
            # write_deps() unconditionally after cmdline()).
            from belfryscad.scad_deps import scan_dependencies, write_deps_file
            if not write_deps_file(args.deps_file, [args.output], scan_dependencies(args.file)):
                code = 1

        raise SystemExit(code)

    _only_with_output = {
        "-D": args.defines, "-p/-P": args.param_file or args.param_set,
        "-d/--deps": args.deps_file, "-m/--make-cmd": args.make_cmd,
        "--animate/--animate_dir": args.animate is not None or args.animate_dir,
        "-q/--quiet": args.quiet, "--hardwarnings": args.hardwarnings,
        "--export-format": args.export_format, "--backend": args.backend,
        "--split-components": args.split_components,
        "--pdf-paper-size/--pdf-orientation/--pdf-no-scale/--pdf-grid":
            args.pdf_paper_size or args.pdf_orientation or args.pdf_no_scale or args.pdf_grid,
        "--strict-commas": args.strict_commas,
        "--summary/--summary-file": args.summary or args.summary_file,
        "--imgsize/--camera/--autocenter/--viewall/--projection/--view/--colorscheme":
            args.camera or args.autocenter or args.viewall or args.projection or args.view or args.colorscheme,
    }
    ignored = [name for name, used in _only_with_output.items() if used]
    if ignored:
        print(f"belfryscad: {', '.join(ignored)} only apply together with -o/--output; ignoring", file=sys.stderr)

    _run_gui([args.file, *args.more_files] if args.file else [],
             no_save_prompts=args.no_save_prompts or args.testing,
             ai_echo=args.ai_echo, ai_prompt=args.ai, testing=args.testing,
             mode="render" if args.render else "preview" if args.preview else "")


if __name__ == "__main__":
    main()
