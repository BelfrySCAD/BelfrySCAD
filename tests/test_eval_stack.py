"""A QThread with EVAL_STACK_BYTES evaluates a 4,900-term sum (the parser refuses more than 5,000 levels); on the
default 512 KB macOS QThread stack, 1,000 terms crashed. In a subprocess,
since a stack overflow kills the process."""
import subprocess
import sys

CHILD = r'''
import sys
from PySide6.QtCore import QCoreApplication, QThread
from openscad_cpp_evaluator import Evaluator
from belfryscad.eval_stack import EVAL_STACK_BYTES
open(sys.argv[1], "w").write("x = " + "+".join(["1"] * 4900) + "; echo(x);")
app = QCoreApplication([])
class T(QThread):
    def run(self):
        Evaluator(echo_fn=lambda *a: None).evaluate(sys.argv[1], {})
        print("ok")
t = T()
t.setStackSize(EVAL_STACK_BYTES)
t.start()
t.wait()
'''


def test_an_eval_thread_survives_a_deep_expression(tmp_path):
    r = subprocess.run([sys.executable, "-c", CHILD, str(tmp_path / "deep.scad")],
                       capture_output=True, text=True, timeout=120)
    assert r.returncode == 0 and "ok" in r.stdout, r.stderr[-2000:]


def test_the_command_line_evaluates_on_a_big_stack_thread():
    """The CLI's main thread has only what the OS gave it (1 MB on Windows),
    and a 4,900-deep expression needs 4-8 MB to compile."""
    import threading

    import pytest

    from belfryscad.eval_stack import on_eval_stack
    assert on_eval_stack(lambda: threading.current_thread().name) == "eval"
    with pytest.raises(ValueError):
        on_eval_stack(int, "x")
    names = []   # already off the main thread: runs in place
    t = threading.Thread(target=lambda: names.append(on_eval_stack(lambda: threading.current_thread().name)),
                         name="other")
    t.start()
    t.join()
    assert names == ["other"]
