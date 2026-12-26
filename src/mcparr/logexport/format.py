"""Syslog records (PRD section 8).

A record is RFC 5424 (``<PRI>1 TIMESTAMP HOSTNAME APP-NAME PROCID MSGID - MSG``) or RFC 3164
(``<PRI>Mmm dd hh:mm:ss HOSTNAME TAG: MSG``), app name ``mcparr``, its severity mapped from the
entry's level. The message is one JSON object, or plain text for collectors that cannot parse JSON.

Every record is one line: control characters in any text (CR and LF included) are escaped, so text
from a service cannot forge a second record, and the header fields hold only the printable ASCII
the RFCs allow. A record longer than the destination's ``max_bytes`` has its text fields cut, with
a marker, until it fits; over UDP the limit is at most 2048 bytes (RFC 5426 section 3.2). The 5424
message carries no byte order mark, so it is ``MSG-ANY`` (section 6.4) and a collector can parse
the JSON from its first byte. RFC 3164 has no time zone; its timestamp is UTC.

In plain text, an activity record is ``tool call`` and its ``key=value`` pairs. The tool, outcome,
client and instance values come from the MCP client or are about it: one that holds a space, a
``"`` or an ``=`` is quoted, with ``"`` escaped, so it cannot pass for more pairs (#35). The
arguments come last and run to the end of the line. A failed call's ``reason=`` comes just before
them (#421).
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Final

from mcparr.config import FACILITIES, Framing, LogDestination, MessageFormat, SyslogFormat
from mcparr.db import ActivityRecord, LogRecord

APP_NAME: Final = "mcparr"
CUT_MARKER: Final = "…[cut]"
STREAMS: Final = ("app", "activity")

# RFC 5424 section 6.2.1, table 2.
_SEVERITY: Final = {"critical": 2, "error": 3, "warning": 4, "info": 6, "debug": 7}
_MONTHS: Final = (
    "Jan",
    "Feb",
    "Mar",
    "Apr",
    "May",
    "Jun",
    "Jul",
    "Aug",
    "Sep",
    "Oct",
    "Nov",
    "Dec",
)
# C0, DEL, C1, and the Unicode line and paragraph separators.
_CONTROL: Final = re.compile(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]")
_NAMED: Final = {"\n": "\\n", "\r": "\\r", "\t": "\\t"}

Value = str | int | float | bool | None


@dataclass(frozen=True)
class Entry:
    """One record of a stream, as exported: ``fields`` are its stream's own fields."""

    stream: str
    id: int
    time: float
    level: str
    message: str
    process: str | None = None
    fields: Mapping[str, Value] = field(default_factory=dict)


def app_entry(record: LogRecord) -> Entry:
    return Entry(
        stream="app",
        id=record.id,
        time=record.time,
        level=record.level.lower(),
        message=record.message,
        process=record.process,
        fields={"logger": record.logger, "process": record.process},
    )


def activity_entry(record: ActivityRecord) -> Entry:
    entry = record.entry
    return Entry(
        stream="activity",
        id=record.id,
        time=entry.time,
        level="info" if entry.outcome == "ok" else "warning",
        message=f"tool call {entry.tool}: {entry.outcome}",
        fields={
            "client": entry.client,
            "tool": entry.tool,
            "instance": entry.instance,
            "arguments": entry.arguments,
            "outcome": entry.outcome,
            "duration_ms": entry.duration_ms,
            "result_bytes": entry.result_bytes,
            # Only for a failed call, so a record of any other has the fields it always had (#421).
            **({"reason": entry.reason} if entry.reason is not None else {}),
            # The name the token had at the call, so a later rename does not change a line already
            # sent. Over HTTP only; a record of a call over stdio has the fields it always had.
            **({"token": entry.token_name} if entry.token_name is not None else {}),
        },
    )


def probe_entry(now: float) -> Entry:
    """The one record a destination's Test button sends."""
    return Entry(
        stream="app",
        id=0,
        time=now,
        level="info",
        message="MCParr log export test message",
        process="server",
        fields={"logger": "mcparr.logexport", "process": "server"},
    )


def escape_text(text: str) -> str:
    r"""Plain text on one line: backslashes doubled, control characters as \n, \r, \t or \uXXXX."""
    text = text.replace("\\", "\\\\")
    return _CONTROL.sub(lambda m: _NAMED.get(m.group(), f"\\u{ord(m.group()):04x}"), text)


_NEEDS_QUOTES: Final = re.compile(r'[\s"=]')


def _pair_value(value: Value) -> str:
    """A ``key=value`` pair's value, escaped as :func:`escape_text` does, and quoted when it holds
    a space, a ``"`` or an ``=`` (or is empty)."""
    text = escape_text(str(value))
    if text and not _NEEDS_QUOTES.search(text):
        return text
    return '"' + text.replace('"', '\\"') + '"'


def _json(payload: Mapping[str, Value]) -> str:
    # json.dumps escapes C0; the rest of the control set becomes \uXXXX, still valid JSON.
    text = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    return _CONTROL.sub(lambda m: f"\\u{ord(m.group()):04x}", text)


def header_field(value: str | None, limit: int) -> str:
    """A header field: printable US-ASCII without spaces (RFC 5424 section 6), or ``-``."""
    cleaned = "".join(c for c in value or "" if "\x21" <= c <= "\x7e")[:limit]
    return cleaned or "-"


# A stored time outside what datetime holds (only a tampered database has one) is clamped.
_LAST_SECOND: Final = 253402300799.0  # 9999-12-31T23:59:59Z


def _when(epoch: float) -> datetime:
    clamped = min(max(epoch, 0.0), _LAST_SECOND) if math.isfinite(epoch) else 0.0
    return datetime.fromtimestamp(clamped, UTC)


def _iso(epoch: float) -> str:
    return _when(epoch).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _cut(value: Value, budget: int | None) -> tuple[Value, bool]:
    if budget is None or not isinstance(value, str) or len(value) <= budget:
        return value, False
    return value[:budget] + CUT_MARKER, True


def _message(entry: Entry, destination: LogDestination, budget: int | None) -> str:
    message, cut = _cut(entry.message, budget)
    fields: dict[str, Value] = {}
    for name, value in entry.fields.items():
        fields[name], was_cut = _cut(value, budget)
        cut = cut or was_cut
    if destination.message is MessageFormat.JSON:
        payload: dict[str, Value] = {
            "time": _iso(entry.time),
            "stream": entry.stream,
            "level": entry.level,
            "message": message,
            **fields,
        }
        if cut:
            payload["truncated"] = True
        return _json(payload)
    if entry.stream == "activity":
        # Each part escaped on its own, so the quotes' own backslashes are not doubled.
        return (
            f"tool call tool={_pair_value(fields['tool'])}"
            f" outcome={_pair_value(fields['outcome'])}"
            f" client={_pair_value(fields['client'])}"
            f" instance={_pair_value(fields['instance'] or '-')}"
            f" duration_ms={fields['duration_ms']} result_bytes={fields['result_bytes']}"
            + (f" reason={_pair_value(fields['reason'])}" if "reason" in fields else "")
            + (f" token={_pair_value(fields['token'])}" if "token" in fields else "")
            + f" arguments={escape_text(str(fields['arguments']))}"
        )
    text = f"{entry.level} {fields.get('logger', '-')}: {message}"
    return escape_text(str(text))


def _record(entry: Entry, destination: LogDestination, hostname: str, budget: int | None) -> bytes:
    severity = _SEVERITY.get(entry.level, _SEVERITY["info"])
    pri = FACILITIES[destination.facility] * 8 + severity
    host = header_field(destination.hostname or hostname, 255)
    message = _message(entry, destination, budget)
    if destination.format is SyslogFormat.RFC5424:
        procid = header_field(entry.process, 128)
        msgid = header_field(entry.stream, 32)
        line = f"<{pri}>1 {_iso(entry.time)} {host} {APP_NAME} {procid} {msgid} - {message}"
    else:
        when = _when(entry.time)
        stamp = f"{_MONTHS[when.month - 1]} {when.day:2d} {when:%H:%M:%S}"
        line = f"<{pri}>{stamp} {host} {APP_NAME}: {message}"
    return line.encode("utf-8", "replace")


def record(entry: Entry, destination: LogDestination, hostname: str) -> bytes:
    """The record for ``entry``, at most ``destination.max_bytes`` long."""
    whole = _record(entry, destination, hostname, None)
    limit = destination.effective_max_bytes
    if len(whole) <= limit:
        return whole
    # The longest budget per text field that fits, found by bisection.
    low, high = (
        0,
        max([len(entry.message), *(len(v) for v in entry.fields.values() if isinstance(v, str))]),
    )
    best = _record(entry, destination, hostname, 0)
    while low <= high:
        middle = (low + high) // 2
        candidate = _record(entry, destination, hostname, middle)
        if len(candidate) <= limit:
            best, low = candidate, middle + 1
        else:
            high = middle - 1
    if len(best) <= limit:
        return best
    # Only a header longer than the limit is left; cut the bytes, at a character boundary.
    marker = CUT_MARKER.encode()
    return best[: limit - len(marker)].decode("utf-8", "ignore").encode() + marker


def frame(data: bytes, framing: Framing | None) -> bytes:
    """RFC 6587 framing for a stream transport; ``None`` (UDP) sends the record as it is."""
    if framing is None:
        return data
    if framing is Framing.OCTET_COUNTING:
        return f"{len(data)} ".encode() + data
    return data + b"\n"
