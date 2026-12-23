"""Whether a coverage tracer is on, for a timing test whose limit holds for a plain run only.

The timing step runs with no coverage, so the limits that compare with main are the plain ones. A
tracer taxes each line the code runs, and the masker has more lines than main's code, so a ratio
to main is higher under it (for Docker's 1,500 texts with five held values, 1.42 to 1.44 plain and
1.57 to 1.59 traced, measured on one machine).
"""

from __future__ import annotations

import sys


def traced() -> bool:
    """Whether a tracer is on (a run under coverage), which makes the code about 4 times slower."""
    return sys.gettrace() is not None or bool(sys.monitoring.get_tool(sys.monitoring.COVERAGE_ID))
