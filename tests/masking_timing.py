"""How the timing tests that compare with main allow for a coverage tracer.

A tracer (a run under coverage, as CI and the gate run the timing step) taxes each line the code
runs, and the masker has more lines than main's code, so a ratio to main is higher under it. For
the 1,500 texts with five held values of Docker's kind, measured on one machine: 1.42 to 1.44 in a
plain run and 1.57 to 1.59 traced. The limit that says what it means is the plain one; a traced
run only has to stay in the same order.
"""

from __future__ import annotations

import sys


def traced() -> bool:
    """Whether a tracer is on (a run under coverage), which makes the code about 4 times slower."""
    return sys.gettrace() is not None or bool(sys.monitoring.get_tool(sys.monitoring.COVERAGE_ID))


def bound(plain: float, under_tracer: float = 2.0) -> float:
    """The limit for a run with no tracer, or the looser one for a run with one."""
    return under_tracer if traced() else plain
