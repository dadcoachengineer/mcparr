"""The log check for administrators (#480): what MCParr would hide in a container's recent log,
as counts and nothing else.

It reads the log by the path ``docker_logs`` does: the same two requests (``inspect`` and
``logs``), the same framing and the same masking of each line (``docker._line``), so what it counts
is what an assistant would have been given, under the settings in force. It counts the markers the
masker wrote in those lines. No line, value or name leaves this module: the answer is a handful of
integers and two flags.

What a marker tells (pinned by ``tests/test_docker_log_check.py``, which sends one line for each):

- ``[REDACTED-URL]``: a tracker link, any link with ``announce`` or ``scrape`` in it, hidden whole.
- ``://[REDACTED]@``: a link with a login (user information), the login hidden.
- ``[REDACTED-EMAIL]`` and ``[REDACTED-IP]``: an email address, an IPv4 or IPv6 address.
- the other ``[REDACTED]`` and ``[REDACTED-HOST]``: some other value the masker hid. Which pass hid
  it (a key in a query, a token, a cookie, a header, a long hexadecimal run, a password) is not
  in the marker, so it is not told apart: one count, named for what it is.

A link that MCParr leaves as it is is not counted. A text that already reads ``[REDACTED`` in the
log is counted apart (``already_hidden``): the app hid something before MCParr saw it. Every marker
found is the masker's: before a line is masked, the start of any text in it that reads like a
marker (or like a numbered marker's first form) is changed to ``[REDACTE_D``, which hides nothing
and says nothing, so the log cannot write a marker of its own, and no count is taken away from what
the masker hid. The counts are a help, not a promise: a value in a form MCParr does not know is
not counted.

The work ends by itself: lines are masked newest first, and it stops at its time or at its budget
of bytes, saying how far it got. No thread is left working.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import Final

import anyio

from mcparr.kinds.common import as_read, flag
from mcparr.kinds.docker import (
    KIND,
    MAX_LINE_BYTES,
    NAME_PATTERN,
    Options,
    Stream,
    _blank,
    _inspect,
    _line,
    raw_lines,
)
from mcparr.safety.fence import clean_text
from mcparr.safety.redact import REDACTED, REDACTED_EMAIL, REDACTED_HOST, REDACTED_IP, REDACTED_URL
from mcparr.tools.registry import BadArguments, NotFound, ToolContext, UnexpectedAnswer

# The most lines read, the most `docker_logs` gives in one call. One request, none to make up for
# blank lines.
CHECK_LINES: Final = 500
# What ends the check: the read and the masking after it. The masking stops by itself at this time
# (a line at a time); the harder limit is the caller's, for a read that does not end.
CHECK_SECONDS: Final = 15.0
HARD_SECONDS: Final = CHECK_SECONDS + 5.0
# The most bytes of lines masked in one check, past which it stops and says so. 500 lines of the
# most a line is read to (8 KiB) are 4 MiB; a log of ordinary lines is far under this.
CHECK_BYTES: Final = 2 * 1024 * 1024
# The one condition that decides whether a container that is not in the instance's
# ``log_containers`` may be checked. The owner decides it: True reads the log of any container the
# administrator names, since reading it is how they decide whether to allow it.
CHECK_UNTICKED: Final = True

_LOGIN: Final = "://" + REDACTED + "@"
_NAME: Final = re.compile(NAME_PATTERN)
_LOOKALIKE: Final = "[REDACTED"
_INERT: Final = "[REDACTE_D"


@dataclass(frozen=True)
class Counts:
    tracker_links: int = 0
    links_with_login: int = 0
    emails: int = 0
    addresses: int = 0
    other_values: int = 0

    def __add__(self, other: Counts) -> Counts:
        return Counts(
            self.tracker_links + other.tracker_links,
            self.links_with_login + other.links_with_login,
            self.emails + other.emails,
            self.addresses + other.addresses,
            self.other_values + other.other_values,
        )


@dataclass(frozen=True)
class LogCheck:
    """What a check found. Integers and flags: nothing from the log."""

    # Lines that show something, among those checked.
    lines_read: int
    lines_asked: int
    # Lines masked, blank ones too, newest first, and lines the answer held.
    lines_checked: int
    lines_available: int
    counts: Counts
    # Places in the checked lines where the log itself already says ``[REDACTED``: an app that hid
    # a value before MCParr saw it. Not in ``counts``, which holds what MCParr's masker wrote.
    already_hidden: int
    # The container is in the instance's ``log_containers`` now: an assistant can read its log.
    listed: bool
    # Why it stopped before the oldest line: "time" or "size", else None.
    stopped: str | None


def count_markers(text: str) -> Counts:
    """The markers in one line as an assistant reads it (:func:`as_read`), by what each is."""
    logins = text.count(_LOGIN)
    return Counts(
        tracker_links=text.count(REDACTED_URL),
        links_with_login=logins,
        emails=text.count(REDACTED_EMAIL),
        addresses=text.count(REDACTED_IP),
        other_values=text.count(REDACTED) - logins + text.count(REDACTED_HOST),
    )


def _defused(found: list[int]) -> Callable[[str], str]:
    """The last step on a line's text before the masker gets it, in the form the fence leaves it
    (:func:`clean_text`: invisible and control characters gone, line breaks spaces): the places
    where it reads ``[REDACTED`` are counted in ``found`` and changed to ``[REDACTE_D``. The masker
    and what follows it (a cut, the fence, the reading of its escapes) only keep, hide or cut text,
    and none of them joins two pieces, so no marker in what it gives is the log's own."""

    def defuse(text: str) -> str:
        text = clean_text(text)
        found[0] += text.count(_LOOKALIKE)
        return text.replace(_LOOKALIKE, _INERT)

    return defuse


def _checked(
    raws: list[tuple[Stream | None, bytes, bool]], deadline: float
) -> tuple[Counts, int, int, int, str | None]:
    """Mask the lines newest first and count their markers; stop at ``deadline`` or past
    :data:`CHECK_BYTES`. Runs in a worker thread, and ends by itself, at most one line after the
    time: a line being masked is not interrupted, so a check may run past the limit by that line
    (at most 8 KiB)."""
    counts = Counts()
    shown = checked = 0
    found = [0]
    spent = 0
    stopped: str | None = None
    for stream, raw, first in reversed(raws):
        if time.monotonic() >= deadline:
            stopped = "time"
            break
        if spent >= CHECK_BYTES:
            stopped = "size"
            break
        spent += min(len(raw), MAX_LINE_BYTES)
        line = _line(stream, raw, first=first, prepare=_defused(found))
        checked += 1
        if not _blank(line):
            shown += 1
            counts += count_markers(as_read(line.text))
    return counts, shown, checked, found[0], stopped


async def check_log(
    context: ToolContext, instance: str, container: str, *, seconds: float | None = None
) -> LogCheck:
    """Read the last :data:`CHECK_LINES` lines of ``container``'s log on ``instance`` and count
    what would be hidden. Call it where ``docker_logs`` is called (the held values, the settings
    of the call). Raises :class:`NotFound` for a container Docker does not have."""
    deadline = time.monotonic() + (CHECK_SECONDS if seconds is None else seconds)
    if _NAME.fullmatch(container) is None:
        raise BadArguments("a container name is letters, digits, dots, dashes and underscores")
    options = context.options(instance)
    if not isinstance(options, Options):
        raise BadArguments(f"{KIND} instance {instance!r} is not a Docker instance")
    listed = container in options.log_containers
    if not listed and not CHECK_UNTICKED:
        raise BadArguments("the log of a container that is not checked in the list is not read")
    client = context.client(instance)
    try:
        found = await _inspect(client, container)
        if found.get("Name") != f"/{container}":
            raise NotFound(f"{KIND} instance {instance!r}: no container has that name")
        config = found.get("Config")
        tty = flag(config.get("Tty")) if isinstance(config, dict) else None
        if tty is None:
            raise UnexpectedAnswer(
                f"{KIND} instance {instance!r}: the inspection has no TTY setting"
            )
        response = await client.send("logs", path={"name": container}, query={"tail": CHECK_LINES})
        content = response.content
    finally:
        await client.aclose()
    raws = await anyio.to_thread.run_sync(raw_lines, content, tty, CHECK_LINES)
    counts, shown, checked, hidden, stopped = await anyio.to_thread.run_sync(
        _checked, raws, deadline
    )
    return LogCheck(
        lines_read=shown,
        lines_asked=CHECK_LINES,
        lines_checked=checked,
        lines_available=len(raws),
        counts=counts,
        already_hidden=hidden,
        listed=listed,
        stopped=stopped,
    )
