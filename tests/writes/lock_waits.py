"""The journal's waits for a lock it found held, seen at its own ``flock``, so that a test can say
what was answered while a call waited without saying how long anything takes."""

from __future__ import annotations

import fcntl
import threading
import types

import pytest

from mcparr.writes import journal

GAVE_UP_SECONDS = 30.0  # a thread stands this long at the most; a test that needs longer is stuck


class LockWaits:
    """Until ``go`` is set, a worker thread that finds the journal's lock held stands still there,
    so whatever is answered meanwhile has not waited for it, and none of the journal's own limits
    on a wait can end it first. The thread then tries the lock again. Make this on the loop's
    thread; ``threads`` holds every thread that found the lock held. ``gave_up`` says that a
    thread stopped standing before ``go`` was set: something waited for it, so what a test saw
    answered proves nothing. Every test that uses this asserts that it did not."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.go = threading.Event()
        self.threads: set[int] = set()
        self.gave_up = False
        loop = threading.get_ident()

        def flock(fd: int, operation: int) -> None:
            try:
                fcntl.flock(fd, operation)
            except BlockingIOError:
                self.threads.add(threading.get_ident())
                if threading.get_ident() == loop or self.go.is_set():
                    raise
                if not self.go.wait(GAVE_UP_SECONDS):
                    self.gave_up = True
                fcntl.flock(fd, operation)

        names = ("LOCK_SH", "LOCK_EX", "LOCK_NB", "LOCK_UN")
        seen = types.SimpleNamespace(flock=flock, **{n: getattr(fcntl, n) for n in names})
        monkeypatch.setattr(journal, "fcntl", seen)
