"""The event loop's clock, moved by a test: a deadline passes at once, however long it is.

A test of what happens at a deadline either waits for it or gives a call a deadline too short for a
busy machine to keep. With this one it gives the call its usual, long deadline, and moves the clock
on at the moment it means: no real time passes, and a machine that stops for a second or two
changes nothing."""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager

import anyio.lowlevel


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
def loop_clock() -> Iterator[LoopClock]:
    """The running loop's clock, for the time of the ``with`` block."""
    loop = asyncio.get_running_loop()
    real, clock = loop.time, LoopClock()
    loop.time = lambda: real() + clock.ahead  # type: ignore[method-assign]
    try:
        yield clock
    finally:
        loop.time = real  # type: ignore[method-assign]
