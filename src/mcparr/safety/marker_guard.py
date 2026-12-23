"""The numbering is an addition to a result, never a reason for one to fail (#333, step 4c).

Every function of :mod:`mcparr.safety.markers` runs on text a service wrote, so any of them may
meet an input nobody thought of. What must hold, with any one of them raising: the call answers as
it does without numbers, no sentinel is in the answer, and one warning is logged for the call, not
one for each text. The code below is the only place that catches, and it is used at the few places
where the numbering is entered from the rest of MCParr:

- :func:`attempt`, around a step that writes markers into one text or one result (``text()``, an
  error result, the size of a result, the last step of a call);
- :func:`contained`, around a whole call, which holds that call's failure state and starts its
  numbering;
- the reload of the service (``McpService._hold_for_log``), which calls :func:`attempt` and turns
  numbering off for the process if the table cannot be cleaned.

It catches only the numbering. A text is masked before it reaches any of these places, and what
masks it is never called inside one, so a failure of the masking still hides everything, as it
did. Once one step of a call has failed, the call writes no more numbers: its texts keep the plain
markers they have, and the end of the call turns each sentinel it wrote into the plain marker it
stands for with :func:`plain_markers`, which needs nothing but one compiled pattern.

Nothing here logs a value: an exception's text can hold the text that made it fail, so only its
class and the place where it was raised are written down.
"""

from __future__ import annotations

import contextlib
import contextvars
import logging
import threading
import traceback
from collections.abc import Callable, Iterator
from typing import Any

from mcparr.safety.markers import SENTINEL

_log = logging.getLogger(__name__)


class _State:
    """What one call knows of its failure: that a step failed, and that it was said once."""

    def __init__(self) -> None:
        self.failed = False
        self._lock = threading.Lock()

    def fail(self, step: str, error: Exception) -> None:
        with self._lock:
            first = not self.failed
            self.failed = True
        if first:
            _log.warning("numbering failed in %s; this call has no numbers%s", step, _where(error))


def _where(error: Exception) -> str:
    """The class of ``error`` and where it was raised, never its text."""
    frames = traceback.extract_tb(error.__traceback__)
    place = f" at {frames[-1].name}:{frames[-1].lineno}" if frames else ""
    return f" ({type(error).__name__}{place})"


_STATE: contextvars.ContextVar[_State | None] = contextvars.ContextVar(
    "mcparr_numbering_state", default=None
)


def failed() -> bool:
    """Whether a step of this call has failed, so that it has no numbers."""
    state = _STATE.get()
    return state is not None and state.failed


def attempt[T](
    step: str, run: Callable[..., T], fallback: Callable[[], T], *args: Any, **kwargs: Any
) -> T:
    """``run(*args, **kwargs)``, or ``fallback()`` where the numbering has failed in this call
    already or fails now. A failure is logged once for the call. Not for masking: ``run`` is a
    step that adds numbers to text that is masked already."""
    state = _STATE.get()
    if state is not None and state.failed:
        return fallback()
    try:
        return run(*args, **kwargs)
    except Exception as error:  # noqa: BLE001 - numbers are an addition: see the module text
        if state is not None:
            state.fail(step, error)
        else:
            _log.warning("numbering failed in %s%s", step, _where(error))
        return fallback()


@contextlib.contextmanager
def contained[T](
    start: Callable[[], contextlib.AbstractContextManager[T]] | None,
) -> Iterator[T | None]:
    """The failure state of one call, and the numbering of it, started by ``start`` (None for a
    call with no numbering): within the block, :func:`attempt` and :func:`failed` are the call's.
    If starting fails, the call has no numbers."""
    state = _State()
    token = _STATE.set(state)
    try:
        with contextlib.ExitStack() as stack:
            found: T | None = None
            if start is not None:
                try:
                    found = stack.enter_context(start())
                except Exception as error:  # noqa: BLE001 - numbers are an addition
                    state.fail("starting the numbering", error)
            yield found
    finally:
        _STATE.reset(token)


def plain_markers[V](value: V) -> V:
    """``value``, strings, lists and dicts as a tool gives them, with each sentinel written as
    the plain marker it stands for. It reads the sentinel itself: ``~`` after the kind where the
    plain marker names the kind (``[REDACTED-IP]``), ``^`` where it is ``[REDACTED]``. The last
    resort of a failed call, with nothing of the numbering behind it but the pattern."""
    if isinstance(value, str):
        return _plain(value) if ("~" in value or "^" in value) else value  # type: ignore[return-value]
    if isinstance(value, list):
        return [plain_markers(item) for item in value]  # type: ignore[return-value]
    if isinstance(value, dict):
        return {plain_markers(k): plain_markers(v) for k, v in value.items()}  # type: ignore[return-value]
    return value


def _plain(text: str) -> str:
    return SENTINEL.sub(
        lambda m: "[REDACTED]" if m.group(2) == "^" else f"[REDACTED-{m.group(1)}]", text
    )
