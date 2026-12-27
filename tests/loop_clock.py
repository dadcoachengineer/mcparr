"""The event loop's clock, moved by a test: a deadline passes at once, however long it is.

A test of what happens at a deadline either waits for it or gives a call a deadline too short for a
busy machine to keep. With this one it gives the call its usual, long deadline, and moves the clock
on at the moment it means: no real time passes, and a machine that stops for a second or two
changes nothing.

The clock still runs with the machine's unless it is held ``still``: then only the test moves it, so
two deadlines a few seconds apart stay that far apart however long the work between them takes. No
timer of the loop fires then but by ``forward``, so a test waits for a state, not for a time."""

from __future__ import annotations

import asyncio
import time
from collections.abc import Iterator
from contextlib import contextmanager

import anyio.lowlevel

# Real seconds: a clock held still longer runs again, so that nothing hangs. Well above the time a
# test waits for a state, so that no deadline that is too long fires while the test still waits.
HELD_LIMIT = 90.0


class LoopClock:
    """How far the loop's clock is ahead of the machine's."""

    def __init__(self) -> None:
        self.ahead = 0.0

    async def forward(self, seconds: float) -> None:
        """Move the clock on by ``seconds`` and let every timer that is now due run, as the
        machine's clock would have by then. Not cancelled itself by a deadline that passes."""
        self.ahead += seconds
        with anyio.CancelScope(shield=True):
            for _ in range(3):
                await anyio.lowlevel.checkpoint()


@contextmanager
def loop_clock(*, still: bool = False) -> Iterator[LoopClock]:
    """The running loop's clock, for the time of the ``with`` block; with ``still``, one that only
    ``forward`` moves."""
    loop = asyncio.get_running_loop()
    real, clock = loop.time, LoopClock()
    start, started = real(), time.monotonic()

    def held() -> float:
        return start + max(0.0, time.monotonic() - started - HELD_LIMIT) + clock.ahead

    loop.time = held if still else lambda: real() + clock.ahead  # type: ignore[method-assign]
    try:
        yield clock
    finally:
        loop.time = real  # type: ignore[method-assign]
