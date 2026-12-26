"""OpenAudible (PRD sections 4 and 5): its status, read from the files it writes.

OpenAudible's source is not published, so what follows was confirmed on an install, not in
source: OpenAudible 5.4 on Linux, its files read as structure only on 2026-12-19 (#247). It has
no API that MCParr uses. In its ``OpenAudible`` folder it writes:

- ``status.json``: a JSON object whose ``status`` object holds its library counts (``Books``,
  ``To_Download``, ...) as strings of digits, what it is downloading and converting (an empty
  string when idle), and ``Connected`` and ``License``. Its ``version`` is OpenAudible's. The same
  file lists the commands OpenAudible accepts and the file to write them to: MCParr reads it and
  never writes anything. It is rewritten when OpenAudible's state changes, not on a timer.
- ``tmp/log.txt``: java.util.logging's XML format, a ``<record>`` per message (its ``<date>`` in
  UTC, ``<level>``, ``<class>``, ``<method>`` and ``<message>``), with no closing ``</log>`` while
  OpenAudible runs. It starts afresh when OpenAudible starts.

And in its library folder, ``books.json``: the library, a JSON list with an object per book. Its
keys and their types were read on one install (about 500 books, 3.5 MB), never its values
(#249). It holds the Audible account id, download links, file names and paths beside each book's
title, so it is optional, and only read if the administrator names it. Then
``openaudible_status`` reads only its modified time: the last time OpenAudible saved its library.
A file that cannot be read does not fail that call: ``library_saved`` is null and
``library_error`` names the error's type. And ``stack_find`` reads it (at most 32 MiB, one book
at a time) to find a title, keeping only each book's title, author, narrator, series and its
number, release year, length and ASIN (checked for its form) (:data:`BOOK_FIELDS`): every
other field is dropped as each book is read, and never returned. Of a book it returns, it
also reads its ``files`` list, and of each entry only ``kind`` and ``type`` (never ``path``),
to say which audio types the library lists for the book: what the library lists, not files
checked on disk. On one install OpenAudible rewrote ``books.json`` in place (the same file across
a save), so a single-file mount saw each save; this
is observed, not documented by OpenAudible.

The log's messages hold the Audible account name, a device id and a sync token, and titles and
paths, beside what MCParr wants. So MCParr reads only records of the kinds below, each by its
class, method and a pattern for the whole message, and returns their fields, never a message:
OpenAudible's start (its version), a library scan's results, a library save, a download or
conversion finished (its title, redacted and fenced, and the queue's counts), and a queue
drained. A record at WARNING or above is returned by its level, class and method only: no such
record was seen, so no message of one is known to be safe.
"""

from __future__ import annotations

import html
import json
import os
import re
import stat
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated, Any, Final, Literal

import anyio
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from mcparr.config import KindSchema
from mcparr.files import (
    FileTooLargeError,
    NotRegularFileError,
    feed_regular,
    read_in_thread,
    read_regular,
    read_tail,
)
from mcparr.kinds.base import ServiceKind, clean_version
from mcparr.kinds.common import (
    asin,
    choose_instance,
    fold,
    number,
    plain_word,
    text,
    word,
)
from mcparr.kinds.servarr import OffsetInput
from mcparr.masking_policy import ValueKind
from mcparr.outbound.jsonarray import ArrayReader
from mcparr.safety.redact import redact
from mcparr.tools.registry import (
    Internal,
    TooLarge,
    ToolContext,
    ToolError,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
    Unreadable,
)
from mcparr.words import counted

KIND: Final = "openaudible"
STATUS_BYTES: Final = 64 * 1024
TAIL_BYTES: Final = 2 * 1024 * 1024
DEFAULT_EVENTS: Final = 20
MAX_EVENTS: Final = 100
# books.json, for stack_find: one install's library of about 500 books took 3.5 MB.
LIBRARY_BYTES: Final = 32 * 1024 * 1024
# The most books a search looks at, and the most of a title it matches: as much as is shown.
MAX_BOOKS: Final = 50_000
MAX_TITLE: Final = 300
# The most title text a search folds, counted as the characters each title has before and after
# folding. A library of real books that fits in LIBRARY_BYTES folds less (one install's books took
# about 7 KB each, so 32 MiB holds about 4,800, or 2.9 million even if every title is 300 ASCII
# characters long). The slowest title text measured is 120 U+0F75, 120 U+0F73 and 60 U+FF9E a
# title: each decomposes into combining marks that must be reordered. 32 MiB of it stops at this
# budget after 1.6 s on one fast machine. Each entry of a returned book's files list counts as one.
MAX_FOLDED: Final = 3_000_000
# The most entries of a returned book's files list a search looks at: a real library's largest
# book held 65 files. A book that lists more is none OpenAudible wrote, so the file is not searched.
MAX_FILES: Final = 1_000
# The most distinct audio types a returned book may list: OpenAudible writes a few (AAX, M4B, MP3,
# M4A). A book that lists more is none it wrote, so the file is not searched, as with MAX_FILES.
MAX_AUDIO_TYPES: Final = 8
# A message longer than this is none of the kinds MCParr reads: those are a line or two.
_MAX_MESSAGE: Final = 16 * 1024

_PATH: Final = r"^/[^\x00-\x1f\x7f]*$"
_DATE: Final = re.compile(
    r"([0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})(?:\.[0-9]{1,9})?"
    r"(Z|[+-][0-9]{2}:[0-9]{2})"
)
_IDENTIFIER: Final = re.compile(r"[A-Za-z_$][A-Za-z0-9_$]{0,63}|<init>|<clinit>")
_DIGITS: Final = re.compile(r"[0-9]{1,12}")

type Queue = Literal["download", "convert", "metadata", "cover"]

_QUEUES: Final[dict[str, Queue]] = {
    "DownloadQueue": "download",
    "ConvertQueue": "convert",
    "MetaQueue": "metadata",
    "GetBookImageQueue": "cover",
}
_QUEUE: Final = "(" + "|".join(_QUEUES) + ")"
_STATS: Final = (
    r"size:([0-9]{1,9}) remain:([0-9]{1,9}) success:([0-9]{1,9}) fail:([0-9]{1,9})"
    r" threads:[0-9]{1,4} jobs:[0-9]{1,9}"
)
_STARTED: Final = re.compile(r"audible desktop ([^ ]{1,32}) [a-z0-9_]{1,16}")
_CHANGES: Final = re.compile(
    r"New books: ([0-9]{1,9}) updated: ([0-9]{1,9}) \(any change: [0-9]{1,9}\)"
)
_SCANNED: Final = re.compile(
    r"Scan of library complete\. Books not in library:([0-9]{1,9}) meta errors:([0-9]{1,9})"
)
# Only that it happened: the path after it is never read.
_SAVED: Final = re.compile(r"Saved books \S.*", re.DOTALL)
_COMPLETED: Final = re.compile(rf"{_QUEUE} completed:(.{{1,1000}}) \1 {_STATS}", re.DOTALL)
_DRAINED: Final = re.compile(rf"Drained queue: {_QUEUE} {_STATS} in [0-9]{{1,12}}")

# The status counts MCParr returns, by OpenAudible's name: each a string of digits.
_COUNTS: Final[dict[str, str]] = {
    "Books": "books",
    "Hours": "hours",
    "To_Download": "to_download",
    "To_Convert": "to_convert",
    "AAX_Files": "aax_files",
    "M4B_Files": "m4b_files",
    "M4A_Files": "m4a_files",
    "MP3_Files": "mp3_files",
    "Podcasts": "podcasts",
    "Ignored": "ignored",
    "Missing_Links": "missing_links",
}

type Level = Literal["warning", "severe"]
type EventKind = Literal[
    "started", "library_scanned", "library_saved", "finished", "queue_drained", "problem"
]


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    status_file: Annotated[
        str,
        Field(
            min_length=2,
            max_length=1024,
            pattern=_PATH,
            title="Status file",
            description=(
                "The absolute path of OpenAudible's status.json on a read-only mount: it is "
                "OpenAudible/status.json in its home folder (/config/OpenAudible/status.json in "
                "its container). Mount the file, not the folder, which holds its credentials"
            ),
        ),
    ]
    log_file: Annotated[
        str,
        Field(
            min_length=2,
            max_length=1024,
            pattern=_PATH,
            title="Log file",
            description=(
                "The absolute path of OpenAudible's log.txt on a read-only mount: it is "
                "OpenAudible/tmp/log.txt in its home folder (/config/OpenAudible/tmp/log.txt in "
                "its container). Mount the OpenAudible/tmp folder, not the file: OpenAudible "
                "creates log.txt anew each time it starts (observed on one install), so a "
                "single-file mount goes stale after a restart. On that install the folder held "
                "none of its sign-in, license or web-password files, and log.txt held, among other "
                "values, the account name, a device id, a sync token and decryption keys, as a "
                "single-file mount would: MCParr reads only allowlisted records and never "
                "returns them"
            ),
        ),
    ]
    library_file: Annotated[
        str | None,
        Field(
            min_length=2,
            max_length=1024,
            pattern=_PATH,
            title="Library file (optional)",
            description=(
                "The absolute path of OpenAudible's books.json on a read-only mount, in its "
                "library folder. openaudible_status reads only its modified time. stack_find "
                "searches it by title, keeping only each book's title, author, narrator, series, "
                "release year and length, and the audio types its files list names (never a "
                "path). Leave it out and stack_find does not search OpenAudible"
            ),
        ),
    ] = None


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset(),
    required_parts=frozenset(),
    options=Options,
    url_required=False,
)


def paths(options: BaseModel) -> list[Path]:
    if not isinstance(options, Options):
        raise TypeError("not OpenAudible's options")
    # Only the files that must be there: books.json, if named, is only looked at.
    return [Path(options.status_file), Path(options.log_file)]


class Status(ToolItem):
    version: str | None = Field(description="OpenAudible's version")
    connected: str | None = Field(description="Whether it is connected to Audible, as it says")
    license: str | None = Field(description="Its license state, as it says")
    books: int | None
    hours: int | None = Field(description="Hours of audio in the library")
    to_download: int | None = Field(description="Books not yet downloaded")
    to_convert: int | None = Field(description="Books downloaded and not yet converted")
    aax_files: int | None
    m4b_files: int | None
    m4a_files: int | None
    mp3_files: int | None
    podcasts: int | None
    ignored: int | None
    missing_links: int | None = Field(description="Books with no download link")
    downloading: str | None = Field(description="What it is downloading; null when idle")
    converting: str | None = Field(description="What it is converting; null when idle")
    changed: str | None = Field(description="When OpenAudible last wrote its status, UTC")


class QueueCounts(ToolItem):
    size: int
    remaining: int
    succeeded: int
    failed: int


class Event(ToolItem):
    time: str = Field(description="When it was logged, UTC")
    kind: EventKind
    version: str | None = Field(default=None, description="started: OpenAudible's version")
    new_books: int | None = Field(default=None, description="library_scanned: books added")
    updated_books: int | None = Field(default=None, description="library_scanned: books changed")
    not_in_library: int | None = Field(
        default=None,
        description="library_scanned: its count of books not in library; what it counts is not "
        "confirmed",
    )
    metadata_errors: int | None = Field(default=None, description="library_scanned")
    queue: Queue | None = Field(default=None, description="finished and queue_drained: which queue")
    title: str | None = Field(default=None, description="finished: the book")
    counts: QueueCounts | None = Field(
        default=None, description="finished and queue_drained: the queue's counts at that time"
    )
    level: Level | None = Field(default=None, description="problem: its level")
    source: str | None = Field(
        default=None,
        description="problem: the class and method that logged it; its message is not returned",
    )


class OpenAudibleStatus(ToolOutput):
    items_field = "events"

    instance: str
    status: Status
    library_saved: str | None = Field(
        description="When books.json was last written, UTC; null if no library file is named or "
        "it cannot be read (then library_error says why)"
    )
    library_error: str | None = Field(
        default=None,
        description="Why library_saved is null although a library file is named: the error's "
        "type (FileNotFoundError, PermissionError, ...), never the path",
    )
    events: list[Event] = Field(description="What it logged that MCParr reads, newest first")
    warnings: int = Field(description="Records at WARNING in the part of the log read")
    severe: int = Field(description="Records at SEVERE in the part of the log read")
    records_read: int = Field(description="Records in the part of the log read")
    searched_bytes: int = Field(description="How much of the end of the log was read")
    events_read: int = Field(
        description="How many events the part of the log read holds, which is as far as `offset` "
        "reaches; the log's older records are not read when log_cut says so"
    )
    log_cut: bool = Field(
        description=f"True if the log began before the {TAIL_BYTES // (1024 * 1024)} MiB read, so "
        "its older events are not reached"
    )
    returned: int = Field(description="How many events this answer returns")
    truncated: bool = Field(description="True if more events of the part read follow these")
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def reach(self, arguments: ToolInput) -> int | None:
        return self.events_read if self.log_cut else None

    def text(self) -> str:
        s = self.status
        head = f"{KIND} {self.instance}: {s.books if s.books is not None else '?'} books"
        if s.version:
            head += f", version {s.version}"
        lines = [head]
        lines.append(
            f"to download {_shown(s.to_download)}, to convert {_shown(s.to_convert)}; "
            f"connected {_shown(s.connected)}, license {_shown(s.license)}"
        )
        if s.downloading:
            lines.append(f"downloading {s.downloading}")
        if s.converting:
            lines.append(f"converting {s.converting}")
        if self.library_error is not None:
            lines.append(f"library file cannot be read ({self.library_error})")
        lines.append(
            f"{counted(self.warnings, 'warning')} and {self.severe} severe in the log read"
        )
        lines.extend(_event_line(e) for e in self.events)
        if self.offset:
            lines.append(f"(events {self.offset + 1} to {self.offset + self.returned} of the log)")
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        if not self.log_cut:
            return []
        return [
            f"Only the last {TAIL_BYTES // (1024 * 1024)} MiB of the log is read: older events "
            "are not reached."
        ]


def _shown(value: object) -> str:
    return "?" if value is None else str(value)


def _scanned(event: Event) -> str:
    """A scan's counts: a half of it that was not logged is left out, not shown as unknown."""
    parts = []
    if event.new_books is not None or event.updated_books is not None:
        parts.append(f"{_shown(event.new_books)} new, {_shown(event.updated_books)} updated")
    if event.not_in_library is not None or event.metadata_errors is not None:
        parts.append(
            f"{_shown(event.not_in_library)} not in library, "
            f"{_shown(event.metadata_errors)} metadata errors"
        )
    return "library scanned" + (": " + ", ".join(parts) if parts else "")


def _event_line(event: Event) -> str:
    detail = {
        "started": f"started, version {_shown(event.version)}",
        "library_scanned": _scanned(event),
        "library_saved": "library saved",
        "finished": f"{event.queue} finished: {event.title}",
        "queue_drained": f"{event.queue} queue drained",
        "problem": f"{event.level} from {_shown(event.source)}",
    }[event.kind]
    if event.counts is not None:
        c = event.counts
        detail += f" ({c.succeeded} succeeded, {c.failed} failed, {c.remaining} left)"
    return f"{event.time} {detail}"


def _count(value: object) -> int | None:
    if not isinstance(value, str):
        return None
    digits = value.replace(",", "")
    return int(digits) if _DIGITS.fullmatch(digits) else None


def _utc(seconds: float) -> str | None:
    try:
        moment = datetime.fromtimestamp(seconds, UTC)
        # The year padded here, not by strftime: glibc writes year 5 as "5", not "0005".
        return f"{moment.year:04d}-{moment:%m-%dT%H:%M:%SZ}"
    except (OverflowError, OSError, ValueError):
        return None


def _state(value: object) -> str | None:
    """A state OpenAudible reports ("Yes", "Valid"): letters and spaces only, never a key."""
    state = plain_word(value)
    if state is None or not all(c.isalpha() or c == " " for c in state):
        return None
    # Defence in depth: the redactor reshapes a word of 32 or more letters from a to f (the
    # long-hex shape), and this drops it.
    return word(state) if redact(state) == state else None


def status(content: bytes, changed: float) -> Status:
    """The fields MCParr returns from ``status.json``; raises ValueError if it is not one."""
    data = json.loads(content.decode("utf-8"))
    if not isinstance(data, dict) or not isinstance(data.get("status"), dict):
        raise ValueError("not OpenAudible's status file")
    fields = data["status"]
    version = data.get("version")
    return Status(
        version=clean_version(version) if isinstance(version, str) else None,
        connected=_state(fields.get("Connected")),
        license=_state(fields.get("License")),
        **{name: _count(fields.get(key)) for key, name in _COUNTS.items()},
        downloading=text(KIND, "status.downloading", fields.get("Downloading")),
        converting=text(KIND, "status.converting", fields.get("Converting")),
        changed=_utc(changed),
    )


def _time(value: str) -> str | None:
    matched = _DATE.fullmatch(value)
    if matched is None:
        return None
    try:
        parsed = datetime.fromisoformat(matched.group(1) + matched.group(2).replace("Z", "+00:00"))
        utc = parsed.astimezone(UTC)
        # The year padded here, not by strftime: glibc writes year 5 as "5", not "0005".
        return f"{utc.year:04d}-{utc:%m-%dT%H:%M:%SZ}"
    except (OverflowError, ValueError):
        return None


def _counts(groups: tuple[str | None, ...]) -> QueueCounts:
    size, remaining, succeeded, failed = (int(g or 0) for g in groups)
    return QueueCounts(size=size, remaining=remaining, succeeded=succeeded, failed=failed)


def _event(time: str, cls: str, method: str, message: str) -> Event | None:
    """The event in an INFO record of a kind MCParr reads, or None for any other."""
    where = (cls, method)
    if where == ("AudibleGUI", "<init>"):
        if (m := _STARTED.fullmatch(message)) is not None:
            return Event(time=time, kind="started", version=clean_version(m.group(1)))
    elif where == ("LibraryScanner", "library"):
        if (m := _SCANNED.fullmatch(message)) is not None:
            return Event(
                time=time,
                kind="library_scanned",
                not_in_library=int(m.group(1)),
                metadata_errors=int(m.group(2)),
            )
        if (m := _CHANGES.fullmatch(message)) is not None:
            return Event(
                time=time,
                kind="library_scanned",
                new_books=int(m.group(1)),
                updated_books=int(m.group(2)),
            )
    elif where == ("BookLibrary", "save"):
        if _SAVED.fullmatch(message) is not None:
            return Event(time=time, kind="library_saved")
    elif where == ("Audible", "jobCompleted"):
        m = _COMPLETED.fullmatch(message)
        # Only downloads and conversions: a metadata or cover job runs for every book in a sync.
        if m is not None and _QUEUES[m.group(1)] in ("download", "convert"):
            return Event(
                time=time,
                kind="finished",
                queue=_QUEUES[m.group(1)],
                title=text(KIND, "event.title", m.group(2)),
                counts=_counts(m.group(3, 4, 5, 6)),
            )
    elif where == ("ThreadedQueue", "drain") and (m := _DRAINED.fullmatch(message)) is not None:
        return Event(
            time=time,
            kind="queue_drained",
            queue=_QUEUES[m.group(1)],
            counts=_counts(m.group(2, 3, 4, 5)),
        )
    return None


def _half(event: Event) -> Literal["changes", "totals"] | None:
    """Which record of a scan ``event`` came from, or None if it is not one scan record."""
    if event.kind != "library_scanned":
        return None
    if event.new_books is not None and event.not_in_library is None:
        return "changes"
    if event.not_in_library is not None and event.new_books is None:
        return "totals"
    return None


def _seconds(time: str) -> float | None:
    """An event's time as seconds, or None if it cannot be read: then it pairs with nothing."""
    try:
        return datetime.strptime(time, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC).timestamp()
    except (OverflowError, ValueError):
        return None


def _same_second(merged: list[Event], event: Event) -> int | None:
    """Where in ``merged`` the other record of ``event``'s scan is, logged in the same second,
    either first: the nearest scan record of that second, with only other events of it between.
    Two scans in one second, as changes, changes, totals, totals, pair the second changes with
    the first totals: the log does not say which is which."""
    half = _half(event)
    if half is None:
        return None
    at = len(merged) - 1
    while at >= 0 and merged[at].time == event.time and merged[at].kind != "library_scanned":
        at -= 1
    if at < 0 or merged[at].time != event.time:
        return None
    other = _half(merged[at])
    return at if other is not None and other != half else None


def _paired(changes: Event, totals: Event, time: str) -> Event:
    return changes.model_copy(
        update={
            "time": time,
            "not_in_library": totals.not_in_library,
            "metadata_errors": totals.metadata_errors,
        }
    )


def _merge_scans(events: list[Event]) -> list[Event]:
    """A scan's two records, its changes and its totals, as one event at the later one's time.

    First, records logged in the same second pair, in either order (:func:`_same_second`). Then,
    of the records left, changes right before totals pair if the totals came at most a second
    later, the order the install showed. Any other scan record stays an event of its own, so a
    record whose other half was not read (cut off at the start of the log read) takes none from
    another scan.
    """
    merged: list[Event] = []
    for event in events:
        into = _same_second(merged, event)
        if into is None:
            merged.append(event)
        elif _half(event) == "totals":
            merged[into] = _paired(merged[into], event, event.time)
        else:
            merged[into] = _paired(event, merged[into], event.time)
    paired: list[Event] = []
    for event in merged:
        previous = paired[-1] if paired else None
        if (
            previous is not None
            and _half(previous) == "changes"
            and _half(event) == "totals"
            and (later := _seconds(event.time)) is not None
            and (earlier := _seconds(previous.time)) is not None
            and 0 <= later - earlier <= 1
        ):
            paired[-1] = _paired(previous, event, event.time)
        else:
            paired.append(event)
    return paired


def _records(content: str) -> Iterator[str]:
    """Each whole record's inside, in order: a cut first record and an unfinished last are not.

    Found with ``str.find`` and ``str.rfind``, in time linear in the log's length, so no log
    content can make the search slow. A ``<record>`` with no ``</record>`` before the next is
    not a record.
    """
    at = 0
    while (start := content.find("<record>", at)) != -1:
        end = content.find("</record>", start)
        if end == -1:
            return
        # The last opening tag before the close: earlier ones never closed.
        start = content.rfind("<record>", start, end)
        yield content[start + len("<record>") : end]
        at = end + len("</record>")


def _fields(record: str) -> dict[str, str]:
    """The record's own fields: the first of each, before any ``<exception>`` and its frames."""
    exception = record.find("<exception>")
    own = record if exception == -1 else record[:exception]
    fields: dict[str, str] = {}
    for name in ("date", "level", "class", "method", "message"):
        start = own.find(f"<{name}>")
        if start == -1:
            continue
        start += len(name) + 2
        end = own.find(f"</{name}>", start)
        if end != -1:
            fields[name] = own[start:end]
    return fields


def _source(cls: str, method: str) -> str | None:
    if _IDENTIFIER.fullmatch(cls) is None or _IDENTIFIER.fullmatch(method) is None:
        return None
    source = f"{cls}.{method}"
    return source if redact(source) == source else None


def log(content: bytes) -> tuple[list[Event], int, int, int]:
    """The events in the log, oldest first, and its WARNING, SEVERE and total record counts."""
    events: list[Event] = []
    warnings = severe = total = 0
    for record in _records(content.decode("utf-8", errors="replace")):
        fields = _fields(record)
        time = _time(fields.get("date", ""))
        if time is None:
            continue
        total += 1
        level = fields.get("level", "")
        cls = html.unescape(fields.get("class", "")).rsplit(".", 1)[-1]
        method = html.unescape(fields.get("method", ""))
        if level in ("WARNING", "SEVERE"):
            if level == "WARNING":
                warnings += 1
            else:
                severe += 1
            events.append(
                Event(
                    time=time,
                    kind="problem",
                    level="warning" if level == "WARNING" else "severe",
                    source=_source(cls, method),
                )
            )
        elif level == "INFO" and len(raw := fields.get("message", "")) <= _MAX_MESSAGE:
            message = html.unescape(raw).strip()
            if (event := _event(time, cls, method, message)) is not None:
                events.append(event)
    return _merge_scans(events), warnings, severe, total


def _modified(path: Path) -> float:
    """The modified time of the regular file at ``path``, without reading it."""
    fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0))
    try:
        info = os.fstat(fd)
    finally:
        os.close(fd)
    if not stat.S_ISREG(info.st_mode):
        raise NotRegularFileError(f"{path.name} is not a regular file")
    return info.st_mtime


def _read_status(path: Path) -> tuple[bytes, float]:
    return read_regular(path, STATUS_BYTES), _modified(path)


class StatusInput(OffsetInput):
    limit: int = Field(
        default=DEFAULT_EVENTS,
        ge=1,
        le=MAX_EVENTS,
        description=f"Most log events to return, newest first (1 to {MAX_EVENTS})",
    )


async def openaudible_status(context: ToolContext, arguments: StatusInput) -> OpenAudibleStatus:
    instance = choose_instance(context, KIND, arguments.instance)
    status_path, log_path = context.files(instance)
    options = context.options(instance)
    if not isinstance(options, Options):
        raise Internal(f"{KIND} instance {instance!r}: its options cannot be used")
    try:
        content, changed = await read_in_thread(_read_status, status_path)
        state = status(content, changed)
    except OSError as error:
        name = type(error).__name__
        raise Unreadable(
            f"{KIND} instance {instance!r}: its status file cannot be read ({name})"
        ) from None
    except FileTooLargeError:
        raise TooLarge(
            f"{KIND} instance {instance!r}: its status file is larger than "
            f"{STATUS_BYTES // 1024} KiB"
        ) from None
    except (ValueError, RecursionError):
        raise UnexpectedAnswer(
            f"{KIND} instance {instance!r}: its status file is not OpenAudible's"
        ) from None
    try:
        tail, cut = await read_in_thread(read_tail, log_path, TAIL_BYTES)
    except OSError as error:
        name = type(error).__name__
        raise Unreadable(f"{KIND} instance {instance!r}: its log cannot be read ({name})") from None
    saved: str | None = None
    library_error: str | None = None
    if options.library_file is not None:
        try:
            saved = _utc(await read_in_thread(_modified, Path(options.library_file)))
        except OSError as error:
            library_error = type(error).__name__
    # Parsed off the event loop, so other calls go on meanwhile; the parse is linear and bounded.
    events, warnings, severe, total = await anyio.to_thread.run_sync(log, tail)
    # The log has no way to start later: the page is cut from the events read (the end of the log).
    newest_first = list(reversed(events))
    shown = newest_first[arguments.offset : arguments.offset + arguments.limit]
    return OpenAudibleStatus(
        instance=instance,
        status=state,
        library_saved=saved,
        library_error=library_error,
        events=shown,
        warnings=warnings,
        severe=severe,
        records_read=total,
        searched_bytes=len(tail),
        events_read=len(newest_first),
        log_cut=cut,
        returned=len(shown),
        truncated=arguments.offset + len(shown) < len(newest_first),
        offset=arguments.offset,
    )


# --- the library, for stack_find -----------------------------------------------------------------

# The only fields of a book in books.json that are kept: every other one (the account id, download
# link, file name, files and their paths, ids, links, description, chapters, ...) is dropped as
# each book is read, before anything else looks at it. The files list of a book that is returned
# is read only by :meth:`_Search.listed_audio`, which reads each entry's kind and type only.
BOOK_FIELDS: Final = frozenset(
    {
        "title",
        "author",
        "narrated_by",
        "series_name",
        "series_sequence",
        "release_date",
        "seconds",
        "asin",
    }
)
_RELEASE: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
# An audio type as OpenAudible writes one (AAX, M4B, MP3): any other value is dropped.
_AUDIO_TYPE: Final = re.compile(r"[A-Z0-9]{2,8}")
# Longer than any audiobook: a length past it is not one.
_MAX_SECONDS: Final = 1000 * 3600
# How much of books.json is read at a time.
_CHUNK_BYTES: Final = 1024 * 1024


@dataclass(frozen=True)
class Book:
    """A book found in the library: its untrusted text redacted and fenced."""

    title: str | None
    author: str | None
    narrator: str | None
    series: str | None
    sequence: str | None
    year: int | None
    length: str | None
    # The audio types the library lists for the book, sorted: not files checked on disk.
    audio_types: tuple[str, ...] = ()
    # The book's Audible ASIN as the library writes it, if it has the form of one.
    asin: str | None = None


def kept_fields(element: object) -> dict[str, Any] | None:
    """A book of books.json with only :data:`BOOK_FIELDS`, or None if it is not a JSON object."""
    if not isinstance(element, dict):
        return None
    return {key: element[key] for key in BOOK_FIELDS if key in element}


def _release_year(value: object) -> int | None:
    """The year of a release date written as YYYY-MM-DD; any other form is dropped."""
    if not isinstance(value, str) or _RELEASE.fullmatch(value) is None:
        return None
    try:
        return date.fromisoformat(value).year
    except ValueError:
        return None


def _length(value: object) -> str | None:
    try:
        seconds = number(value)
    except OverflowError:  # a whole number too large for a float
        return None
    if seconds is None or not 0 < seconds < _MAX_SECONDS:
        return None
    hours, minutes = divmod(round(seconds / 60), 60)
    return f"{hours} h {minutes} min" if hours else f"{minutes} min"


def _book(fields: dict[str, Any], audio_types: tuple[str, ...] = ()) -> Book:
    series = text(KIND, "book.series", fields.get("series_name"), max_length=200)
    return Book(
        title=text(KIND, "book.title", fields.get("title")),
        author=text(KIND, "book.author", fields.get("author"), max_length=200),
        narrator=text(KIND, "book.narrator", fields.get("narrated_by"), max_length=200),
        series=series,
        sequence=(
            text(KIND, "book.series_sequence", fields.get("series_sequence"), max_length=20)
            if series is not None
            else None
        ),
        year=_release_year(fields.get("release_date")),
        length=_length(fields.get("seconds")),
        asin=asin(fields.get("asin")),
        audio_types=tuple(
            fenced for t in audio_types if (fenced := text(KIND, "book.audio_type", t)) is not None
        ),
    )


class LibraryTooLargeError(Exception):
    """The file holds more books, or more title text, than a search reads: no real library does."""


class _Search:
    """Each book as it is read: up to ``limit`` whose title holds ``wanted``, and whether there
    may be more. Past :data:`MAX_BOOKS` books, :data:`MAX_FOLDED` of title text and file entries,
    or a returned book with more than :data:`MAX_FILES` file entries or :data:`MAX_AUDIO_TYPES`
    audio types, it raises
    :class:`LibraryTooLargeError`, so the rest of the file is not read."""

    def __init__(self, wanted: str, limit: int) -> None:
        self.folded = fold(wanted)
        self.limit = limit
        self.found: list[Book] = []
        self.more = False
        self.seen = 0
        self.spent = 0

    def __call__(self, element: object) -> None:
        self.seen += 1
        if self.seen > MAX_BOOKS:
            raise LibraryTooLargeError(f"more than {MAX_BOOKS} books")
        fields = kept_fields(element)
        if fields is None or (self.more and len(self.found) == self.limit):
            return
        title = fields.get("title")
        if not isinstance(title, str):
            return
        head = title[:MAX_TITLE]
        folded = fold(head)
        self.spent += len(head) + len(folded)
        if self.spent > MAX_FOLDED:
            raise LibraryTooLargeError(f"more than {MAX_FOLDED} characters of titles")
        if self.folded in folded:
            if len(self.found) == self.limit:
                self.more = True
            else:
                files = element.get("files") if isinstance(element, dict) else None
                self.found.append(_book(fields, self.listed_audio(files)))

    def listed_audio(self, files: object) -> tuple[str, ...]:
        """The audio types the library lists for a book, from its ``files`` list: of each entry,
        only ``kind`` and ``type`` are read, never ``path`` or any other key. A type is kept only
        if its entry's kind is ``audio`` and it is a short run of capitals and digits."""
        if not isinstance(files, list):
            return ()
        if len(files) > MAX_FILES:
            raise LibraryTooLargeError(f"a book with more than {MAX_FILES} files")
        self.spent += len(files)
        if self.spent > MAX_FOLDED:
            raise LibraryTooLargeError(f"more than {MAX_FOLDED} characters and files")
        types: set[str] = set()
        for entry in files:
            if not isinstance(entry, dict) or entry.get("kind") != "audio":
                continue
            listed = entry.get("type")
            if isinstance(listed, str) and _AUDIO_TYPE.fullmatch(listed) is not None:
                types.add(listed)
                if len(types) > MAX_AUDIO_TYPES:
                    raise LibraryTooLargeError(f"a book with more than {MAX_AUDIO_TYPES} types")
        return tuple(sorted(types))


def _search(path: Path, wanted: str, limit: int) -> tuple[list[Book], bool]:
    """The books in the books.json at ``path`` whose title holds ``wanted`` (case and accents
    aside), and whether there may be more. The file is read a piece at a time and parsed one book
    at a time, so only the book being read is held whole. Raises OSError, FileTooLargeError,
    LibraryTooLargeError (as soon as it is known) or ValueError (a JSON list in UTF-8 it is
    not)."""
    search = _Search(wanted, limit)
    reader = ArrayReader(search)
    feed_regular(path, LIBRARY_BYTES, reader.feed, chunk_bytes=_CHUNK_BYTES)
    reader.close()
    return search.found, search.more


def has_library(context: ToolContext, instance: str) -> bool:
    """Whether ``stack_find`` searches ``instance``: only if its library file is named. Options
    that cannot be read count as named, so the search reports why."""
    try:
        options = context.options(instance)
    except (ToolError, ValidationError):
        return True
    return not isinstance(options, Options) or options.library_file is not None


async def find_titles(
    context: ToolContext, instance: str, wanted: str, limit: int
) -> tuple[list[Book], bool]:
    """Books in the instance's ``books.json`` whose title holds ``wanted``, and whether there may
    be more. The file is read and parsed off the event loop, abandoned at the call's deadline."""
    try:
        options = context.options(instance)
    except ValidationError:
        options = None
    if not isinstance(options, Options):
        raise Internal(f"{KIND} instance {instance!r}: its options cannot be used")
    if options.library_file is None:
        raise Unreadable(f"{KIND} instance {instance!r}: no library file is named")
    try:
        return await read_in_thread(_search, Path(options.library_file), wanted, limit)
    except OSError as error:
        name = type(error).__name__
        raise Unreadable(
            f"{KIND} instance {instance!r}: its library file cannot be read ({name})"
        ) from None
    except FileTooLargeError:
        raise TooLarge(
            f"{KIND} instance {instance!r}: its library file is larger than "
            f"{LIBRARY_BYTES // 2**20} MiB, so it was not searched"
        ) from None
    except LibraryTooLargeError:
        raise TooLarge(
            f"{KIND} instance {instance!r}: its library file holds more than MCParr searches, so "
            "it was not searched"
        ) from None
    except (ValueError, RecursionError):
        raise UnexpectedAnswer(
            f"{KIND} instance {instance!r}: its library file could not be read as OpenAudible's "
            "library (it may have been saving); try again"
        ) from None


TOOLS: Final = (
    ToolSpec(
        name="openaudible_status",
        title="OpenAudible status",
        description=(
            "OpenAudible's status, from the files it writes: its library counts (books, hours, "
            "to download, to convert), what it is downloading or converting, whether it is "
            "connected and licensed, when it last saved its library, and recent events from its "
            "log, newest first: library scans, downloads and conversions finished, queues "
            "drained, and warnings by where they came from (never their message)."
        ),
        service=KIND,
        input_model=StatusInput,
        output_model=OpenAudibleStatus,
        run=openaudible_status,
    ),
)

OPENAUDIBLE: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.FILE_PATH,
        }
    ),
    schema=SCHEMA,
    request_list=None,
    probe=None,
    tools=TOOLS,
    paths=paths,
)
