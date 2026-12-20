"""Stack size for every thread that runs the evaluator.

The evaluator recurses once per nesting level of a script, and a sum of N
terms is N levels. A QThread on macOS gets a 512 KB stack, which a 1,000-term
sum overflowed, crashing the app. The parser refuses more than 5,000 levels,
which already runs on an 8 MB main thread; 64 MB leaves ample room. Address
space only: pages are used as the stack grows. (Windows Python refuses 256 MB.)
"""
EVAL_STACK_BYTES = 64 << 20

import threading


def on_eval_stack(fn, *args, **kwargs):
    """fn(*args, **kwargs), run on a thread with EVAL_STACK_BYTES of stack.

    For the command line, which evaluates on the main thread: that has only
    what the OS gave it, 1 MB on Windows, and a script nested to the parser's
    limit needs a few. Any other thread is already one of ours, so fn runs
    there directly.
    """
    if threading.current_thread() is not threading.main_thread():
        return fn(*args, **kwargs)
    out = {}

    def run():
        try:
            out["value"] = fn(*args, **kwargs)
        except BaseException as e:   # re-raised on the caller's thread
            out["error"] = e

    old = threading.stack_size(EVAL_STACK_BYTES)
    try:
        # Daemon, so Ctrl+C on the waiting main thread still ends the process.
        t = threading.Thread(target=run, name="eval", daemon=True)
        t.start()
    finally:
        threading.stack_size(old)
    t.join()
    if "error" in out:
        raise out["error"]
    return out["value"]
