"""The verdict on a GUI driver: a script a test runs in its own process
with the real Qt platform plugin, since offscreen has no GL context."""

import pytest

# What Qt and moderngl say when this machine cannot run a GUI driver at all:
# no display (Linux without X), or no OpenGL 3.3 (the Windows CI runner,
# which offers only Microsoft's basic renderer).
_CANNOT_RUN = {
    "no Qt platform plugin could be initialized": "Qt cannot start here (no display)",
    "Cannot detect window with OpenGL support": "no OpenGL 3.3 context available here",
}


def require_driver_ok(r):
    """Skip when this machine cannot run a GUI; fail, showing the driver's stderr,
    on any other error. Skipping on every non-zero exit let a driver that
    crashed -- an exception in an event handler, a missing widget -- pass
    as "no Qt GUI available here", so its test never ran."""
    if r.returncode == 0:
        return
    err = r.stderr or ""
    for said, why in _CANNOT_RUN.items():
        if said in err:
            pytest.skip(why)
    # Both ends: the first error, and a cascade it set off can run for pages.
    shown = err if len(err) <= 6000 else err[:3000] + "\n[...]\n" + err[-3000:]
    pytest.fail(f"GUI driver exited {r.returncode}:\n{shown}", pytrace=False)
