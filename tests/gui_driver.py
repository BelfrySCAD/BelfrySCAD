"""The verdict on a GUI driver: a script a test runs in its own process
with the real Qt platform plugin, since offscreen has no GL context."""

import pytest

# Qt's own words when it cannot start at all, as on a runner with no display.
_NO_PLATFORM = "no Qt platform plugin could be initialized"


def require_driver_ok(r):
    """Skip when Qt could not start here; fail, showing the driver's stderr,
    on any other error. Skipping on every non-zero exit let a driver that
    crashed -- an exception in an event handler, a missing widget -- pass
    as "no Qt GUI available here", so its test never ran."""
    if r.returncode == 0:
        return
    if _NO_PLATFORM in (r.stderr or ""):
        pytest.skip("Qt cannot start here (no display)")
    pytest.fail(f"GUI driver exited {r.returncode}:\n{(r.stderr or '')[-4000:]}", pytrace=False)
