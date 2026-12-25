"""The log check for administrators (#480): what MCParr would hide in a container's recent log,
as counts and nothing else.

It reads the log by the path ``docker_logs`` does: the same two requests (``inspect`` and
``logs``), the same parser and the same masking of each line (``docker._line``), so what it counts
is what an assistant would have been given, under the settings in force. It counts the markers the
masker wrote in those lines. No line, value or name leaves this module: the answer is a handful of
integers and one flag.

What a marker tells (pinned by ``tests/test_docker_log_check.py``, which sends one line for each):

- ``[REDACTED-URL]``: a tracker link, any link with ``announce`` or ``scrape`` in it, hidden whole.
- ``://[REDACTED]@``: a link with a login (user information), the login hidden.
- ``[REDACTED-EMAIL]`` and ``[REDACTED-IP]``: an email address, an IPv4 or IPv6 address.
- the other ``[REDACTED]`` and ``[REDACTED-HOST]``: some other value the masker hid. Which pass hid
  it (a key in a query, a token, a cookie, a header, a long hexadecimal run, a password) is not
  in the marker, so it is not told apart: one count, named for what it is.

A link that MCParr leaves as it is is not counted. The text of a marker that the log itself holds
is subtracted, so a log that says ``[REDACTED]`` does not count. The counts are a help, not a
promise: a value in a form MCParr does not know is not counted.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

import anyio

from mcparr.kinds.common import flag
from mcparr.kinds.docker import (
    KIND,
    NAME_PATTERN,
    Options,
    _blank,
    _inspect,
    _marked,
    _parsed,
)
from mcparr.safety.redact import REDACTED, REDACTED_EMAIL, REDACTED_HOST, REDACTED_IP, REDACTED_URL
from mcparr.tools.registry import BadArguments, NotFound, ToolContext, UnexpectedAnswer

# The most lines read, the most `docker_logs` gives in one call. One request, none to make up for
# blank lines.
CHECK_LINES: Final = 500
# What ends the whole check, the read and the work after it.
CHECK_SECONDS: Final = 15.0
# The one condition that decides whether a container that is not in the instance's
# ``log_containers`` may be checked. The owner decides it: True reads the log of any container the
# administrator names, since reading it is how they decide whether to allow it.
CHECK_UNTICKED: Final = True

_LOGIN: Final = "://" + REDACTED + "@"
_NAME: Final = re.compile(NAME_PATTERN)


@dataclass(frozen=True)
class Counts:
    tracker_links: int = 0
    links_with_login: int = 0
    emails: int = 0
    addresses: int = 0
    other_values: int = 0


@dataclass(frozen=True)
class LogCheck:
    """What a check found. Integers and a flag: nothing from the log."""

    lines_read: int
    lines_asked: int
    counts: Counts
    # The container is in the instance's ``log_containers`` now: an assistant can read its log.
    listed: bool


def count_findings(texts: list[str], own: bytes = b"") -> Counts:
    """The markers in ``texts``, the lines as an assistant reads them (``docker._marked``), by what
    each marker is. ``own`` is the log's raw bytes: a marker's text in it is the log's own and is
    not a finding."""
    joined = "\n".join(texts)
    raw = own.decode("utf-8", "replace")

    def found(marker: str) -> int:
        return max(0, joined.count(marker) - raw.count(marker))

    logins = min(joined.count(_LOGIN), found(REDACTED))
    return Counts(
        tracker_links=found(REDACTED_URL),
        links_with_login=logins,
        emails=found(REDACTED_EMAIL),
        addresses=found(REDACTED_IP),
        other_values=found(REDACTED) - logins + found(REDACTED_HOST),
    )


async def check_log(context: ToolContext, instance: str, container: str) -> LogCheck:
    """Read the last :data:`CHECK_LINES` lines of ``container``'s log on ``instance`` and count
    what would be hidden. Call it where ``docker_logs`` is called (the held values, the settings
    of the call). Raises :class:`NotFound` for a container Docker does not have."""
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
        parsed, _ = await anyio.to_thread.run_sync(_parsed, content, tty, CHECK_LINES)
    finally:
        await client.aclose()
    lines = [line for line in parsed if not _blank(line)]
    counts = await anyio.to_thread.run_sync(
        count_findings, [_marked(line) for line in lines], content
    )
    return LogCheck(lines_read=len(lines), lines_asked=CHECK_LINES, counts=counts, listed=listed)
