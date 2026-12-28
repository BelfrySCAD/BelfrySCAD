# Debugger Reference

The debugger runs the evaluator in a daemon worker thread (`DebugSession`) and surfaces a single shared `DebuggerPane` (owned by `MainWindow`, not per-tab) with call-stack and variables panels. `_debug_session` and `_debug_tab` on `MainWindow` track the active session and the `FileTab` that started it. The viewport, console, and animate pane are all window-level singletons — there is no per-tab routing. See openscad_cpp_evaluator's `CLAUDE.md` for the evaluator internals referenced below.

## DebugSession (`debugger.py`)

Signals (emitted from the worker thread; Qt queues them to main):

| Signal | Args | When |
|---|---|---|
| `paused` | `origin, line, all_frame_locals, call_stack, partial_bodies, partial_error` | Hit a breakpoint or step |
| `error_break` | `origin, line, msg, all_frame_locals, call_stack, partial_bodies, partial_error` | Any runtime error |
| `finished` | `bodies, id_to_node` | Evaluation completed |
| `errored` | `str` | Unhandled exception after error_break resume |
| `logged` | `str` | Echo/print output from the evaluator (thread-safe via signal) |
| `logged_value` | `str, object` | Function return value (name, value) — viewer-aware alternative to `logged` for step-over/step-out return values |

`partial_bodies`/`partial_error` (Phase 3 — see "Live partial-tree rendering" below) are the result of `_generate_partial_render(generate_partial)`, called right before every emit of `paused`/`error_break`.

`all_frame_locals` is a list of frame dicts, **innermost first**, with an extra `<toplevel>` entry appended when inside a call. `all_frame_locals[0]` matches row 0 (innermost) of the call-stack list. Each entry:

| Key | Contents |
|---|---|
| `"local_scope"` | Eagerly-assigned vars in the frame's `ctx.dyn`: `__let_*` (params, `for`/`let`, assignments so far) and `$*` specials |
| `"outer_scope"` | Global vars from `_root_ctx.dyn` (innermost frame only, when inside a call; parent frames get `{}`) |
| `"dyn_names"` | `set` of names from `dyn` — the only vars editable via the pane |

**Debug hook** — `_make_hook()` returns a closure passed to `Evaluator(debug_hook=...)`. Signature: `hook(line, depth, *, forced, expr_level, expr_depth, origin, get_frames) → (cmd, mods)`. `origin` is the source file path from the AST node's `position.origin` — `None` for the main file, a path string for included files. `get_frames` is a lazy callback that builds `(locals_dict, all_frame_locals), call_stack` only when called, avoiding the cost on non-pausing hook invocations. On resume, the hook records the current `line`, `depth`, and `resolved_origin` as `_step_line`, `_step_depth`, `_step_origin`. Step logic: **over** pauses when `depth ≤ _step_depth` and `line ≠ _step_line` and same origin; **into** pauses when `line ≠ _step_line` or origin changed; **out** pauses when `depth < _step_depth`. All three skip `expr_level` checkpoints. Break-on-first pauses at the first non-expression statement in the toplevel file. Breakpoints are collected from all open tabs as a `{resolved_path: set(lines)}` dict (`MainWindow._collect_breakpoints()`), and the hook resolves `origin` before lookup. This dict isn't fixed for the session's lifetime: `CodeEditor.breakpoints_changed` (emitted from `toggle_breakpoint()`, and whenever an edit moves a breakpoint -- breakpoints are `_LineMarks` in `editor.py`, anchored cursors that follow their line of code as lines are added or removed above it, like bookmarks) is connected, for every tab, to `MainWindow._on_breakpoints_changed()`, which — while a session is running or paused (`DebugSession.is_running()`) — recomputes the full dict and pushes it via `DebugSession.set_breakpoints()`. Without this, a breakpoint added mid-session (e.g. while paused, to catch the *next* iteration of a loop) would silently have no effect until Restart, since the hook only ever read the dict captured at `start()`. When pausing in an included file, `MainWindow._show_debug_line()` opens the file in a new tab (or switches to it if already open) and highlights the execution line via `set_execution_line()`, which uses `scroll_to_line()` to ensure at least 5 lines of context above and below; `_clear_all_execution_lines()` clears stale highlights across all tabs first. The hook builds a **display** call stack with a `("toplevel", "<toplevel>", None)` entry appended before emitting `paused`, blocking on a `threading.Event`.

**Fast continue** — the hook's `set_fast_continue(breakpoints, hook_skippable, step_depth)` callback tells the evaluator which stops it may run past without calling into Python (`Evaluator::setFastContinueBreakpoints`; all script code runs compiled, so this is purely about hook calls). `_apply_fast_continue()` (called from every `hook()` exit point) passes `None` — call the hook at every stop — while a `step_into`/`step_to_child` is active (both end at the very next statement, possibly one level deeper) or `_break_on_first`/`_pause_requested` is set. A plain `continue` passes the breakpoints with `hook_skippable=True`, so only a line with a breakpoint calls the hook. `step_over`/`step_out` pass the breakpoints and the depth they end at (`_step_depth`, or one less for out): a deeper stop with no breakpoint skips the hook, so stepping over a call into a long loop does not come back to Python once per pass, while a breakpoint inside it is still honoured.

**Pause during execution** — `DebugSession.pause()` sets `_pause_requested`. The hook checks/consumes this flag at the top of every call, triggering an immediate pause regardless of breakpoints or step state — useful for interrupting a long-running evaluation.

**Error break** — `Evaluator(error_break_fn=self._error_break)` intercepts every `error()` call before raising `EvalError`. `_error_break` emits `error_break` and blocks until the user resumes; afterward `EvalError` propagates normally (caught by `_run`, triggers `errored`).

## Live partial-tree rendering (Phase 3)

The hook needs no reference to the evaluator and keeps no tree bookkeeping of its own: `debug_evaluate()` passes the hook a `generate_partial` callable (openscad_cpp_evaluator's `Evaluator::generatePartialTree()`), which reads the C++ evaluator's own in-progress tree stack directly, flattened across every nesting level. See openscad_cpp_evaluator's `CLAUDE.md` for the two-pass resolve/generate design this depends on: the partial tree can be generated at any point, since resolve never depends on a node's generated bodies.

`_generate_partial_render(generate_partial)` (module-level function in `debugger.py`) calls that callable for whatever has been resolved so far, converts the result via `bodies_from_dicts()`, and returns `(bodies, None)` on success or `(None, str(e))` if a generate step raises. Called from both `hook()` and `_error_break()`, right before every `paused`/`error_break` emit — so **every** pause (breakpoint hit, Step Into/Over/Out, the Pause button, and error breaks) triggers a live regeneration, not just step commands that cross a module-call boundary. `MainWindow` passes `self._csg_cache` (a `ManifoldCache`, see openscad_cpp_evaluator's `CLAUDE.md`) to `DebugSession(manifold_cache=...)`, which hands it to `debug_evaluate()`, so partial generation here benefits from the same content-hash cache the main render path uses, with no debugger-specific caching code of its own: within one debug session the evaluator's tree persists across consecutive pauses, so every previously-stepped-past subtree becomes a guaranteed cache hit on later pauses — the cost no longer grows with the tree across a session the way it did before this cache existed.

**Generates from every level of the evaluator's in-progress tree stack flattened together, not just the finished top-level tree.** This flattening happens inside `Evaluator::generatePartialTree()` on the C++ side; nothing here has to reach into evaluator internals for it. A `CSGNode` only gets appended to its parent's accumulator once that parent's own resolve step returns — so for a script whose whole geometry is one deeply-nested top-level statement (e.g. `difference(){union(){cube();sphere();}cylinder();}`), the top-level tree stays completely empty for the *entire* time spent stepping through `cube()`/`sphere()`/`cylinder()`, since `difference()`'s own `CSGNode` isn't appended anywhere until every child (transitively) has finished resolving. Using only the top-level tree here would mean the live preview never shows anything until the whole script finishes — exactly backwards from the point of this feature. Flattening every level of the stack picks up already-resolved leaves (e.g. `cube()`'s `CSGNode` sitting in `union()`'s still-in-progress accumulator) regardless of how many enclosing statements haven't finished yet.

`MainWindow._on_debug_paused`/`_on_debug_error_break` receive the two new trailing args: if `partial_bodies is not None`, `self._viewport.load_geometry(partial_bodies)` runs before `set_paused`/`set_error_break`, so the viewport shows a growing partial model at each pause instead of staying blank for the whole session (previously: `_start_debug()` cleared the viewport and nothing repainted it until `finished`). `partial_error`, when set, is forwarded to `DebuggerPane.set_paused`/`set_error_break`'s new `partial_error` keyword, which shows a small warning label (`⚠ live view stale: {msg}`) below the status label — the viewport keeps showing the last successfully rendered geometry, but the warning flags that it's now potentially stale. The warning clears on the next successful partial render, or when `set_running()`/`set_idle()` runs (a fresh run or leaving debug mode makes a warning about the *previous* pause moot).

**Camera position on pause**: `_on_debug_paused` only reapplies `$vpt`/`$vpr`/`$vpd`/`$vpf` to the viewport camera for names the innermost frame's `dyn_explicit` set says the *script itself* assigned (the `dyn_explicit` set the evaluator puts on each frame — `EvalContext::dynExplicit` in openscad_cpp_evaluator's `include/openscad_cpp_evaluator/eval_context.hpp`) — not just any `$vp*` name present in scope, which would always be true since they're pre-seeded from the current camera at debug start (`MainWindow._viewport_params`). Without this distinction, every single pause would silently snap the camera back to wherever it was when the debug session started, discarding any manual orbit/pan/zoom the user did while stepping through — the seeded value looks identical to an explicit one by simple dict-membership, so the fix has to track "explicitly assigned" separately from "merely present."

A partial-render failure is not expected to come from mere incompleteness — every `generate_fn`'s empty/partial-child handling (Phase 2) already tolerates a tree with fewer children than its final form will have (e.g. `union`/`difference`/`intersection` are no-ops that return their one child unaltered with only one operand resolved so far). A real failure here is more likely a genuine script problem (e.g. malformed `polygon()` points) surfacing earlier than usual, via the live preview, rather than only at the end of evaluation.

## Call stack display

Displayed as a top-down call chain: `<toplevel>` at the top, then outermost callee, down to the innermost (currently executing) frame at the bottom. `_call_stack` in the evaluator is outermost-first; the display stack is `[("toplevel", ...)] + list(call_stack)` (no reversal), built in both `_make_hook()` and `_error_break()`. `_all_frame_locals` is reordered to match: `list(reversed(all_frame_locals))` = `[toplevel, outermost, ..., innermost]`. The stack is a 3-column `QTableWidget` (`self._stack_list`, Name/File/Line, Line right-aligned) — each non-toplevel row shows `name()` / the declaration file (`decl_pos`) / its line. The stack list initially selects the innermost frame (`_innermost_row`, the last row).

`<toplevel>`'s File/Line columns show where it's "at": the `call_pos` of the first real call in the stack if one exists, otherwise the current pause line — same position `_stack_positions` already computed for navigation (see below). A blank `origin` (the main file's top-level nodes have `position.origin is None`) falls back to `main_file`/`os.path.basename(main_file)` — the file path of the tab that started the session, passed into `set_paused`/`set_error_break` as `main_file` by `MainWindow._on_debug_paused`/`_on_debug_error_break` (`self._debug_tab.file_path or ""`) — so both `<toplevel>` and any frame declared in the main (saved) file show its name instead of a blank File column.

**Frame navigation** — clicking a call-stack entry navigates to where that frame calls the next one down. `_populate_stack` stores `(file_path, line)` per row in `_stack_positions`: each frame's position is the `call_pos` of its callee (the next entry in the stack), except the innermost frame (last row) which stores the current pause point. Clicking emits `frame_selected(file_path, line)`, handled by `MainWindow._on_debug_frame_selected` which opens/switches to the target file's tab and highlights the line. Display labels use `decl_pos` (definition site) for the Name/File/Line columns.

When inside a call, a `<toplevel>` frame (`local_scope` = global scope vars) is at row 0. Clicking `<toplevel>` → Locals shows the file's global declarations. Variable editing is only enabled in the innermost frame's Locals view.

## Per-frame variable inspection

The evaluator builds each frame's locals at a stop (`buildDebugFrames`): a frame's variables live in the VM's slots, so `slotNames` and the per-slot live ranges overlay them onto the frame's context, and an edit made in the pane is written back into the slot (`setVmSlot`). When inside a call, `outer_scope` holds the globals. A `<toplevel>` frame (`local_scope = outer_scope`) is appended when the call stack is non-empty.

**Where the debugger stops.** All script code runs compiled; the compiler marks each instruction where a stop begins, and the VM calls the hook there, once per line per frame (a repeat on the same line is collapsed unless a loop came round). Statement-level stops (`expr_level=False`), which every step command can end on:
- every statement in a statement list (top level, module/if/for/let bodies), and each assignment of a `let`;
- a user function's body entry (so Step Into lands in every function body) and its call sites: a call to a user function, a function literal or a function value, but not a builtin;
- expression-form `echo(…) body` and `assert(…) body`, and a ternary `?:` on another line than its statement's;
- in a list comprehension: each `let` assignment, each `for` variable binding per value, a C-style `for`'s inits, each body entry and its increments, and each `if`/`if-else`.

Expression-level stops (`expr_level=True`), which the step commands skip (only Pause and forced stops end there): the first statement of a module-level `if`/`else` branch taken, and of each `for`/`intersection_for` iteration. The interpreter's other expression-level stops (ternary branch, list-comprehension body and element, `each`) went with it.

The Variables panel has:
- A **filter dropdown**: Local / Global / $special / CONST
- A **search box**: filters the currently-visible rows by case-insensitive substring match on name; re-applied after every repopulate (frame switch, filter/category change, step)
- A **Hiddens checkbox**: when unchecked, names starting with `_` or `$_` are hidden from all filters

Categorization (after the hidden check):
- `$`-prefix → $special
- ALL_UPPERCASE with at least one letter → CONST
- Name in `local_scope` → Local
- Otherwise → Global

`_filtered_vars(frame_data, category, show_hidden)` computes the display dict for the selected category; `DebuggerPane._apply_search_filter()` then hides/shows rows in the resulting table by name substring — it does not affect `_filtered_vars` or category membership. Only vars in `dyn_names` are editable, and only in the Local filter of the innermost frame. `get_modifications()` skips non-editable rows.

Right-clicking a variable in the **DebuggerPane** variable table opens a context menu with **Print to Console** and **View as…** options via `build_viewer_menu()` (from `data_viewers.py`): ListViewer for lists/objects, VNFViewer for `[vertices, faces]` structures, GridViewer for lists of lists of points, PathViewer for point sequences. **Print to Console** emits `DebuggerPane.print_value_to_console(name, value)` (not `print_to_console`) — connected to `MainWindow._on_debug_print_value` → `self._console.append_value(name, value, ...)`, so the value is stored for the console right-click viewer menu. Output routes to the window-level `self._console` (a singleton). See `docs/editor.md § Data Viewers` for viewer details.

Right-clicking a variable name **in the code editor** while the debugger is paused provides the same **Print** and **View** actions. See `docs/editor.md § Editor Context Menu`.

## DebuggerPane states

The keys live in `debugger.py`'s `DEBUG_SHORTCUTS`, and both the QShortcuts
and the buttons' tooltips are built from it -- Qt's CTRL is Command on macOS
and Control elsewhere, so a hand-written symbol gets one platform wrong
(#448).

Toolbar button order: Continue/Pause · Step Over · Step Into · Step to Child · Step Out · Restart · Stop

Keyboard shortcuts (window-scoped `QShortcut` objects on `MainWindow`, connected to `btn.click`):

| Key | Action |
|---|---|
| F12 | Continue / Pause |
| F10 | Step Over |
| F11 | Step Into |
| ⌘F11 (Qt's CTRL) | Step to Child |
| Shift+F11 | Step Out |
| ⌃⇧F12 (Qt's SHIFT+META) | Restart |
| Shift+F12 | Stop |

Continue is F12 rather than VS Code's F5, which is Preview, as in OpenSCAD (#884); F8, the browsers' Resume, is Send to Slicer.

### Button behaviors

**Continue** — Resume execution until the next breakpoint is reached.

**Pause** — Pause execution at the currently executing line. (Continue and Pause share a single button that toggles based on state.)

**Step Over** — Resume execution until code at this call stack level (or shallower, if the function returns) is on another line in the current file, or a breakpoint is reached. It also ends in another file where the code stepped over returns to it: the file that called this module or function, or the main file, also from the end of an `include`. A file that was only passed through is not stopped in: an `include` ahead, or a library that ran the child just left. User-defined function calls at exactly `_step_depth + 1` (direct calls on the stepped-over line) emit `DebugSession.logged_value(display_name, value)`, routed through `MainWindow._on_debug_print_value` → `log_value_to_tab` → `tab.console.append_value`. This stores the original Python value for the console right-click viewer menu. Nested calls within those functions do not print.

**Step Into** — Resume execution until code is on another line or in another file, at any call stack level, or a breakpoint is reached.

**Step to Child** — From a paused module call site (e.g. `foo(bar) {`), resume execution and stop the first time control reaches one of that call's own `{ ... }` children statements — wherever the module body's `children()`/`children(N)` ends up invoking them — regardless of how much of the module's own internal logic (tag filtering, BOSL2 attachment math, etc.) runs first. Unlike Step Over (skips the whole call as one unit) or Step Into (enters the module's own *definition* body, forcing you to step through its internals line by line), this jumps straight to the geometry the *caller* actually wrote. If the module never calls `children()` at all, falls back to stopping when the call returns — the same safety net Step Out relies on, so it can never hang.

Implementation: `Evaluator._check_debug` stashes `self._last_children_positions` — the `(origin, line)` pairs of the paused `ModularCall` node's own top-level, non-declaration children — right before invoking the debug hook, via `Evaluator._child_statement_positions(node)`. This is deliberately *not* threaded through the `debug_hook` callback's own signature (which would require updating every hand-rolled test hook in `tests/test_debugger.py`); instead, `debug_evaluate()` passes the hook a `get_children_positions` callable, which `hook()` calls at resume time, capturing the result into `self._step_to_child_targets` — the same callable-passing pattern as `generate_partial` in the live partial-render feature above. `hook()`'s step dispatch gains a `"to_child"` branch: `step_hit = (resolved_origin, line) in self._step_to_child_targets or depth < self._step_depth` (both gated by `not expr_level`) — the first clause catches whichever child is reached first in execution order (e.g. a module calling `children(1)` before `children(0)`), the second is the call-return fallback.

**Step Out** — Resume execution until the call stack level is less than the current level, or a breakpoint is reached. The return value of the function being exited is emitted via `DebugSession.logged_value` (same viewer-aware path as Step Over).

**Restart** — Restart the program from the beginning and pause at the first line of code (break-on-first).

**Stop** — Stop execution and terminate the debugger session.

### Pane state table

| Method | Status label | Continue/Pause btn | Step buttons | Stop | Restart |
|---|---|---|---|---|---|
| `set_running()` | "Running…" | **Pause** (enabled) | Disabled | Enabled | Enabled |
| `set_paused(line, frames, stack, origin, partial_error)` | "Paused at line N" | **Continue** (enabled) | All enabled | Enabled | Enabled |
| `set_error_break(line, msg, frames, stack, origin, partial_error)` | "Line N: \<error\>" | **Continue** (enabled) | Disabled | Enabled | Enabled |
| `set_idle()` | "Not debugging" | **Continue** (disabled) | Disabled | Disabled | Disabled |

The Continue/Pause button is a single `_btn_continue` widget whose icon/behavior depends on state: running → pause icon, emits `pause_requested`; otherwise → continue icon, emits `continue_requested`. `_set_continue_mode()` restores the continue icon and clears `_is_running`; called at the start of `set_paused`, `set_error_break`, and `set_idle`.

`set_paused`/`set_error_break`'s `partial_error` (Phase 3, default `None`) is forwarded to `_set_partial_warning()`, which shows/hides the `_partial_warn_label` described above.

**Restart** — `_on_debug_restart()` in `main_window.py` stops the current session (`self._debug_session.stop()`, sets `self._debug_session = None`), clears execution line highlights across all tabs, then calls `_start_debug()`. Since `_debug_session` is already `None`, the "already running → continue" guard doesn't fire and a fresh parse + session starts from the top.
