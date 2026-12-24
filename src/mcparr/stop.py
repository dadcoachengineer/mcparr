"""Stopping the server process within Docker's 10 seconds (#449).

``docker stop`` sends SIGTERM and, 10 seconds later, SIGKILL. The server process ends by itself well
before that, whatever a client does, in two parts:

- uvicorn gives open requests :data:`GRACE_SECONDS` and then cancels them, so a client that never
  finishes a request holds nothing;
- :class:`StopGuard` limits the whole stop, not only uvicorn's part: a worker thread that asyncio or
  anyio waits for (masking, a file read), a name lookup in the loop's default executor, a task that
  does not end. After :data:`BUDGET_SECONDS` from the signal it says in one line what was still
  running and ends the process. What MCParr records is committed when it is recorded, so nothing is
  waiting to be written at that moment.

A stdio process does not use any of this: it ends when its client closes the pipe, as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import os
import sys
import threading
from collections import Counter
from collections.abc import Callable
from types import FrameType
from typing import Final

import uvicorn

GRACE_SECONDS: Final = 3
BUDGET_SECONDS: Final = 7.0
EXIT_CUT: Final = 1
# How long the line that says what was cut may take to be written before the process ends anyway.
_SAY_SECONDS: Final = 1.0
# The threads whose names say they belong to a pool that a stop waits for.
_POOLS: Final = ("AnyIO worker thread", "asyncio_")

_log = logging.getLogger("mcparr.stop")


def _end_process(code: int) -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError, ValueError):
            stream.flush()
    os._exit(code)


def _running_tasks(loop: asyncio.AbstractEventLoop | None) -> list[str]:
    """What tasks of the loop are running: the name of each task MCParr started (anyio names it for
    the function it runs), and a count of the rest. Never anything a client sent."""
    if loop is None:
        return []
    for _ in range(3):
        try:
            tasks = asyncio.all_tasks(loop)
        except RuntimeError:  # the set changed while it was read, from another thread
            continue
        names = Counter(
            name if (name := task.get_name()).startswith("mcparr.") else "other tasks"
            for task in tasks
        )
        return [f"{name} x{n}" if n > 1 else name for name, n in sorted(names.items())]
    return []


def _pool_threads() -> int:
    return sum(
        1
        for thread in threading.enumerate()
        if thread.is_alive() and thread.name.startswith(_POOLS)
    )


class StopGuard:
    """The limit on a whole stop. :meth:`begin` starts the clock at the first signal (or at a
    stop the program itself asks for); if the process has not ended by itself after ``budget``
    seconds, a timer thread says what was cut and ends it. A guard that is not ``enforce`` only
    says what was cut, and never ends anything (tests, and a server run in a program)."""

    def __init__(
        self,
        budget: float = BUDGET_SECONDS,
        *,
        enforce: bool = False,
        end: Callable[[int], None] = _end_process,
    ) -> None:
        self._budget = budget
        self._enforce = enforce
        self._end = end
        self._lock = threading.Lock()
        self._started = False
        self._said = False
        self._requests_cut = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._timer: threading.Timer | None = None

    @property
    def begun(self) -> bool:
        return self._started

    def begin(self) -> None:
        """Start the clock, once. Safe to call from a signal handler."""
        with self._lock:
            if self._started:
                return
            self._started = True
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = None
            if self._enforce:
                self._timer = threading.Timer(self._budget, self._expired)
                self._timer.daemon = True
                self._timer.start()

    def disarm(self) -> None:
        """Stop the clock, for a process that is going on after all (tests)."""
        with self._lock:
            if self._timer is not None:
                self._timer.cancel()

    def requests_cut(self, count: int) -> None:
        """uvicorn cancelled ``count`` requests that were still open when its time was up."""
        self._requests_cut += count

    def finish(self) -> None:
        """The stop got as far as the end of the server: say what it cut, if it cut anything."""
        if self._requests_cut:
            self._say(self._line(forced=False))

    def _line(self, *, forced: bool) -> str:
        parts: list[str] = []
        if self._requests_cut:
            parts.append(
                f"{self._requests_cut} open requests cancelled after {GRACE_SECONDS:g} seconds"
            )
        if forced:
            tasks = _running_tasks(self._loop)
            if tasks:
                parts.append("still running: " + ", ".join(tasks))
            pool = _pool_threads()
            if pool:
                parts.append(f"{pool} worker threads alive")
            parts.append(f"the process ended {self._budget:g} seconds after the signal")
        return "stop cut something off: " + "; ".join(parts)

    def _say(self, line: str) -> None:
        with self._lock:
            if self._said:
                return
            self._said = True
        _log.warning("%s", line)

    def _expired(self) -> None:
        line = self._line(forced=True)
        with self._lock:
            first = not self._said
            self._said = True
        if first:
            # The log may itself be what is stuck (a database that is locked): give it a second.
            writer = threading.Thread(target=_log.warning, args=("%s", line), daemon=True)
            writer.start()
            writer.join(_SAY_SECONDS)
        self._end(EXIT_CUT)


class _CutRequests(logging.Filter):
    """uvicorn says, as it cancels the requests still open when its time is up, how many it
    cancelled (``Cancel %s running task(s), timeout graceful shutdown exceeded``). The guard counts
    that and the line is not repeated: MCParr says it once, with the rest, in :meth:`finish`."""

    def __init__(self, guard: StopGuard) -> None:
        super().__init__()
        self._guard = guard

    def filter(self, record: logging.LogRecord) -> bool:
        # The traceback uvicorn logs for each request it cancels, "Exception in ASGI application".
        if record.exc_info and isinstance(record.exc_info[1], asyncio.CancelledError):
            return False
        if isinstance(record.msg, str) and record.msg.startswith("Cancel %s running task"):
            args = record.args
            if isinstance(args, tuple) and args and isinstance(args[0], int):
                self._guard.requests_cut(args[0])
            return False
        return True


def watch_uvicorn(guard: StopGuard) -> Callable[[], None]:
    """Count what uvicorn cancels at the end of its time, for ``guard``. Returns the function that
    stops watching."""
    logger = logging.getLogger("uvicorn.error")
    cut = _CutRequests(guard)
    logger.addFilter(cut)
    return lambda: logger.removeFilter(cut)


class Server(uvicorn.Server):
    """uvicorn's server, which tells ``guard`` when a signal asks it to stop, and ends normally
    after one: uvicorn itself sends the signal to the process again once it has served, which ends
    a process that is not PID 1 on the spot, before anything after the server (the log export's
    place, its lease) is done, and does nothing in a container, where MCParr is PID 1."""

    def __init__(self, config: uvicorn.Config, guard: StopGuard) -> None:
        super().__init__(config)
        self.guard = guard

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self.guard.begin()
        if self.should_exit and sig == 2:  # a second Ctrl-C
            self.force_exit = True
        self.should_exit = True
