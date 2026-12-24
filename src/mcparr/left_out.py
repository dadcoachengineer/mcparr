"""Rows of an app's answer that could not be read and were left out of a result (#540).

A tool that reads a list of rows keeps the ones it can read. The ones it cannot (not an object, or
without the key every row of that app has) are counted here, for the call in progress, and the
server puts one line in front of the result that says how many. A list in which no row can be
read is not counted: it is refused (``kinds.common.read_rows``), never shown as an empty one.
"""

from __future__ import annotations

import contextlib
import contextvars
from collections.abc import Iterator
from dataclasses import dataclass


@dataclass
class Count:
    rows: int = 0


_COUNT: contextvars.ContextVar[Count | None] = contextvars.ContextVar(
    "mcparr_left_out", default=None
)


@contextlib.contextmanager
def counting() -> Iterator[Count]:
    """Within this block, rows that are left out are counted."""
    count = Count()
    token = _COUNT.set(count)
    try:
        yield count
    finally:
        _COUNT.reset(token)


def note(rows: int) -> None:
    """Count ``rows`` left out of the result of the call in progress (none outside a call)."""
    count = _COUNT.get()
    if count is not None and rows > 0:
        count.rows += rows


def line(count: Count) -> str | None:
    """The line for the front of a result, or None where no row was left out."""
    if count.rows <= 0:
        return None
    noun = "row" if count.rows == 1 else "rows"
    return (
        f"Left out: {count.rows} {noun} of the app's answer could not be read "
        "(not in the expected shape), so this result is not the whole answer."
    )
