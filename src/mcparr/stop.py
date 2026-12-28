"""Stopping the server process within Docker's 10 seconds (#449).

``docker stop`` sends SIGTERM and, 10 seconds later, SIGKILL. The server process ends by itself well
before that, whatever a client does, in two parts:

- uvicorn gives open requests :data:`GRACE_SECONDS` and then cancels them, so a client that never
  finishes a request holds nothing;
- :class:`StopGuard` limits the whole stop, not only uvicorn's part: a worker thread that asyncio or
  anyio waits for (masking, a file read), a name lookup in the loop's default executor, a task that
  does not end. After :data:`BUDGET_SECONDS` from the signal it ends the process, and tries to say
  in one line what was still running. What MCParr records is committed when it is recorded, but
  for the end of a change whose write failed and is still being tried (mcparr.writes.harness):
  the process may end before it is written, and its row then says it was sent until a later start
  ends it as unknown.

A stdio process does not use any of this: it ends when its client closes the pipe, as before.
"""

from __future__ import annotations

import asyncio
import contextlib
import itertools
import logging
import os
import signal
import sys
import threading
import time
from collections import Counter
from collections.abc import Callable
from types import FrameType
from typing import Final

import uvicorn

GRACE_SECONDS: Final = 3
BUDGET_SECONDS: Final = 7.0
# After a stop begins, the calls in flight get this long to end and have their answers written,
# before the server stops taking more of its streams down. It comes before the GRACE_SECONDS that
# uvicorn then gives open requests, so the two together, 5 seconds, leave 2 of the BUDGET_SECONDS.
ANSWERS_SECONDS: Final = 2.0
# The key in an HTTP request's scope of the event that is set once the request has been answered
# (the last of its response written) or is over (#552).
ANSWERED_KEY: Final = "mcparr.answered"
EXIT_CUT: Final = 1
# How long the line that says what was cut may take to be written before the process ends anyway.
_SAY_SECONDS: Final = 1.0
# How often the watchdog looks at the clock.
_POLL_SECONDS: Final = 0.1
# The threads whose names say they belong to a pool that a stop waits for.
_POOLS: Final = ("AnyIO worker thread", "asyncio_")

_log = logging.getLogger("mcparr.stop")


def _flush() -> None:
    for stream in (sys.stdout, sys.stderr):
        with contextlib.suppress(OSError, ValueError):
            stream.flush()


def _end_process(code: int) -> None:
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
    """The limit on a whole stop. :meth:`begin` notes the time of the first signal (or of a stop
    the program itself asks for). A watchdog thread, started before any signal by :meth:`arm`,
    ends the process if it has not ended by itself ``budget`` seconds after that.

    :meth:`begin` runs in a signal handler, on whatever the main thread was doing, so it only sets
    plain attributes: it takes no lock, starts no thread and writes no log. A second signal that
    arrives inside the first handler runs the same code again, which is harmless. Nor does the
    watchdog wait for anything the main thread may hold: the process ends first, and the log line
    (and the flush of the output) is written by a helper thread that is given ``say_seconds``,
    since the log's own locks may be held by the main thread. A guard that is not ``enforce``
    never ends anything (tests, and a server run in a program)."""

    def __init__(
        self,
        budget: float = BUDGET_SECONDS,
        *,
        enforce: bool = False,
        end: Callable[[int], None] = _end_process,
        poll: float = _POLL_SECONDS,
        say_seconds: float = _SAY_SECONDS,
    ) -> None:
        self._budget = budget
        self._enforce = enforce
        self._end = end
        self._poll = poll
        self._say_seconds = say_seconds
        self._begun_at: float | None = None
        self._disarmed = False
        self._claim = itertools.count()
        self._requests_cut = 0
        self._calls_cut: list[str] = []
        self._answers_unwritten = 0
        self._loop: asyncio.AbstractEventLoop | None = None
        self._watchdog: threading.Thread | None = None

    @property
    def begun(self) -> bool:
        return self._begun_at is not None

    def arm(self) -> None:
        """Start the watchdog. Not from a signal handler. Without ``enforce`` it does nothing."""
        if self._enforce and self._watchdog is None:
            self._watchdog = threading.Thread(target=self._watch, name="stop guard", daemon=True)
            self._watchdog.start()

    def begin(self) -> None:
        """Note that the stop began. Safe in a signal handler, also inside another one."""
        if self._begun_at is None:
            try:
                self._loop = asyncio.get_running_loop()
            except RuntimeError:
                self._loop = None
            self._begun_at = time.monotonic()

    def disarm(self) -> None:
        """Stop the watchdog, for a process that is going on after all (tests)."""
        self._disarmed = True

    def requests_cut(self, count: int) -> None:
        """uvicorn cancelled ``count`` requests that were still open when its time was up."""
        self._requests_cut += count

    def calls_cut(self, names: list[str]) -> None:
        """Tool calls in flight were ended by the stop: ``names`` are the tools' names."""
        self._calls_cut = names

    def answers_unwritten(self, count: int) -> None:
        """``count`` answers of the calls ended were not written when the time for them was up."""
        self._answers_unwritten = count

    def finish(self) -> None:
        """The stop got as far as the end of the server: say what it cut, if it cut anything."""
        if (self._requests_cut or self._calls_cut or self._answers_unwritten) and next(
            self._claim
        ) == 0:
            _log.warning("%s", self._line(forced=False))

    def _line(self, *, forced: bool) -> str:
        parts: list[str] = []
        if self._requests_cut:
            parts.append(
                f"{self._requests_cut} open requests cancelled after {GRACE_SECONDS:g} seconds"
            )
        if self._calls_cut:
            count = len(self._calls_cut)
            parts.append(
                f"{count} tool call{'s' * (count != 1)} ended: {', '.join(self._calls_cut)}"
            )
        if self._answers_unwritten:
            count = self._answers_unwritten
            parts.append(
                f"{count} answer{'s' * (count != 1)} not written within {ANSWERS_SECONDS:g} seconds"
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

    def _watch(self) -> None:
        while not self._disarmed:
            time.sleep(self._poll)
            begun = self._begun_at
            if begun is not None and time.monotonic() - begun >= self._budget:
                self._expired()
                return

    def _say(self) -> None:
        if next(self._claim) == 0:
            _log.warning("%s", self._line(forced=True))
        _flush()

    def _expired(self) -> None:
        # Best effort and short: the log, and the output's lock, may be held by the main thread.
        writer = threading.Thread(target=self._say, name="stop line", daemon=True)
        writer.start()
        writer.join(self._say_seconds)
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
    place, its lease) is done, and does nothing in a container, where MCParr is PID 1.

    ``should_exit``, which uvicorn's loop and the MCP library's event streams both watch, is true
    only once ``calls_ended`` is too. A caller that sets ``calls_ended`` to False before serving
    ends the tool calls in flight first, and sets it True again: their error results then reach
    streams that are still open (#491). The default lets a signal act at once."""

    calls_ended = True
    _requested = False

    def __init__(self, config: uvicorn.Config, guard: StopGuard) -> None:
        super().__init__(config)
        self.guard = guard

    @property
    def should_exit(self) -> bool:
        return self._requested and self.calls_ended

    @should_exit.setter
    def should_exit(self, value: bool) -> None:
        self._requested = value

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self.guard.begin()
        if self._requested and sig == signal.SIGINT:  # a second Ctrl-C
            self.force_exit = True
        self._requested = True
