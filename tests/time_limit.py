"""Run a call under a time limit, so a search that never ends fails a test rather than freezing
the run."""

from __future__ import annotations

import contextvars
import threading
from collections.abc import Callable


def within[T](seconds: float, call: Callable[[], T]) -> T:
    """``call()``, in this context, failing the test if it takes more than ``seconds``. The call
    runs in a daemon thread, which a run that never ends leaves behind."""
    context = contextvars.copy_context()
    done: list[T] = []
    failed: list[BaseException] = []

    def run() -> None:
        try:
            done.append(context.run(call))
        except BaseException as error:  # noqa: BLE001 - raised again in the test, below
            failed.append(error)

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    thread.join(seconds)
    if failed:
        raise failed[0]
    assert done, f"not done in {seconds} s"
    return done[0]
