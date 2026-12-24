"""Why a call failed, in MCParr's own words (#421).

A failed call is recorded with one word from :data:`REASONS`. The word is chosen where the error
is raised, from the error's type or a code set there, never from the text of its message, so it
can hold nothing an app sent and needs no masking. What fits no word is ``internal``.
"""

from __future__ import annotations

from typing import Final

UNREACHABLE: Final = "unreachable"
TIMED_OUT: Final = "timed out"
WAITED: Final = "waited"
REFUSED: Final = "refused"
NOT_FOUND: Final = "not found"
UNKNOWN_INSTANCE: Final = "unknown instance"
NOT_CONFIRMED: Final = "not confirmed"
BAD_ARGUMENTS: Final = "bad arguments"
TOO_LARGE: Final = "too large"
SWITCHED_OFF: Final = "switched off"
UNEXPECTED_ANSWER: Final = "unexpected answer"
APP_ERROR: Final = "app error"
UNREADABLE: Final = "unreadable"
STOPPED: Final = "stopped"
INTERNAL: Final = "internal"

# In the order docs/web-interface.md explains them.
REASONS: Final = (
    UNREACHABLE,
    TIMED_OUT,
    WAITED,
    REFUSED,
    NOT_FOUND,
    UNKNOWN_INSTANCE,
    NOT_CONFIRMED,
    BAD_ARGUMENTS,
    TOO_LARGE,
    SWITCHED_OFF,
    UNEXPECTED_ANSWER,
    APP_ERROR,
    UNREADABLE,
    STOPPED,
    INTERNAL,
)


def for_status(status: int) -> str:
    """The word for an HTTP error status an app answered with: the number is the only thing read."""
    if status in (401, 403):
        return REFUSED
    if status == 404:
        return NOT_FOUND
    return APP_ERROR


def of(error: BaseException) -> str:
    """The word for ``error``: the ``code`` its class or its raise site gave it when that is a word
    of :data:`REASONS`, else ``internal``. It never reads the error's message."""
    code = getattr(error, "code", None)
    return code if isinstance(code, str) and code in REASONS else INTERNAL
