"""The one log line for an app that could not be reached.

Only a failure of the connection itself gets it: :func:`connection_failure` knows a closed list,
and anything else is logged as before, where it is logged at all. The line is a warning, at most
one a minute for each app and cause, however many requests fail; the full error follows at debug
level. Both are masked like every record (:mod:`mcparr.applog`).
"""

from __future__ import annotations

import errno
import logging
import socket
import ssl
from collections.abc import Iterator
from typing import Final

import httpx

from mcparr.applog import REFUSAL_LOG_SECONDS, CoalescedLog

NAME_NOT_FOUND: Final = "name not found"
REFUSED: Final = "connection refused"
UNREACHABLE: Final = "network unreachable"
TIMED_OUT: Final = "timed out"
TLS: Final = "TLS failed"
DROPPED: Final = "connection dropped"

_NO_ROUTE: Final = frozenset(
    {errno.ENETUNREACH, errno.EHOSTUNREACH, errno.ENETDOWN, errno.EHOSTDOWN}
)
# h11's and httpcore's words for a connection that ended early. Their other RemoteProtocolErrors
# are an answer that is not HTTP, which is no connection failure.
_ENDED_EARLY: Final = ("Server disconnected", "peer closed connection")

_log = logging.getLogger("mcparr.apps")
line = CoalescedLog(_log, REFUSAL_LOG_SECONDS)


def _causes(error: BaseException) -> Iterator[BaseException]:
    """``error`` and everything it was raised from, the members of a group included."""
    waiting, seen = [error], set[int]()
    while waiting:
        found = waiting.pop()
        if id(found) in seen:
            continue
        seen.add(id(found))
        yield found
        if isinstance(found, BaseExceptionGroup):
            waiting.extend(found.exceptions)
        if (cause := found.__cause__ or found.__context__) is not None:
            waiting.append(cause)


def connection_failure(error: httpx.HTTPError) -> str | None:
    """What failed, where ``error`` is an expected failure of the connection, else None."""
    if isinstance(error, httpx.ConnectTimeout | httpx.ReadTimeout | httpx.WriteTimeout):
        return TIMED_OUT
    if isinstance(error, httpx.RemoteProtocolError):
        return DROPPED if str(error).startswith(_ENDED_EARLY) else None
    if not isinstance(error, httpx.ConnectError | httpx.ReadError | httpx.WriteError):
        return None
    causes = list(_causes(error))
    if any(isinstance(c, ssl.SSLError) for c in causes):
        return TLS
    if not isinstance(error, httpx.ConnectError):
        return DROPPED
    if any(isinstance(c, socket.gaierror) for c in causes):
        return NAME_NOT_FOUND
    if any(isinstance(c, ConnectionRefusedError) for c in causes):
        return REFUSED
    if any(isinstance(c, ConnectionResetError | ConnectionAbortedError) for c in causes):
        return DROPPED
    if any(isinstance(c, OSError) and c.errno in _NO_ROUTE for c in causes):
        return UNREACHABLE
    return None


def say_down(kind: str, instance: str, what: str, error: BaseException | None = None) -> bool:
    """Log that ``instance`` could not be reached, ``what`` being one of the words above. Whether
    this failure's line was written, and not only counted."""
    # Imported here: the interface's names for the apps import this package's client.
    from mcparr.web.instances import app_name

    app = f"{app_name(kind)} ({instance})"
    written = line(f"{app}: can't be reached: {what}")
    if error is not None:
        _log.debug("%s: the full error", app, exc_info=error)
    return written
