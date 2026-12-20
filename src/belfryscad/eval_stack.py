"""Stack size for every thread that runs the evaluator.

The evaluator recurses once per nesting level of a script, and a sum of N
terms is N levels. A QThread on macOS gets a 512 KB stack, which a 1,000-term
sum overflowed, crashing the app. The parser refuses more than 5,000 levels,
which already runs on an 8 MB main thread; 64 MB leaves ample room. Address
space only: pages are used as the stack grows. (Windows Python refuses 256 MB.)
"""
EVAL_STACK_BYTES = 64 << 20
