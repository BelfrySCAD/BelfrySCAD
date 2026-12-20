"""Stack size for every thread that runs the evaluator.

The evaluator recurses once per nesting level of a script, and a sum of N
terms is N levels. A QThread on macOS gets a 512 KB stack, which a 1,000-term
sum overflowed, crashing the app; 256 MB took 50,000. It is address space
only: pages are used as the stack grows.
"""
EVAL_STACK_BYTES = 256 << 20
