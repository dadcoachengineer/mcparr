"""The journal of changes: written before a change is sent, and never altered.

**Chain.** Each row's ``mac`` is an HMAC, with the key in ``journal.key``, over the row's columns
and the ``mac`` of the row before it (``prev``). The first row follows 64 zeros, or, after old
rows were removed, the hash kept in ``journal_anchor``. This shows a row edited, removed, moved
or added in the middle. It does not show a chain cut short, and whoever can write the data
directory can read the key and rewrite everything.

**Head file.** ``journal.head`` names the newest row. It is written after each row is committed,
so a crash in between leaves the database one row past it, which is repaired. Any other
difference (a restored or cut database, a removed or edited head file) locks changes until the
owner says a backup was restored on purpose. A data directory restored as a whole, key, head and
database together, looks untouched.

The whole chain is walked at a server's start, before a change is recorded as about to be sent,
before old rows are removed, at an acknowledgement and by ``verify``. Other rows are appended after
a look at the newest row and the head file only, so that many refusals do not cost ever more.

One process appends at a time: a lock on the data directory is held from reading the head to
writing it. The chain is walked in a read transaction under that lock, so other writers of the
database are not held up; the write transaction that follows only looks that the newest row and
the head file are still those the walk saw, checks and inserts. An older row that someone edits
by hand during a walk is found by the next walk of the whole chain.

Nothing here is made until the first row: no key, no head file.

Every method reads and writes the disk: call it from a worker thread.
"""

from __future__ import annotations

import contextlib
import dataclasses
import errno
import fcntl
import hashlib
import hmac
import ipaddress
import json
import logging
import math
import os
import re
import secrets
import shutil
import sqlite3
import stat
import sys
import tempfile
import threading
import time
from collections.abc import Awaitable, Callable, Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from enum import Enum
from pathlib import Path
from typing import TYPE_CHECKING, Final

import anyio
import anyio.to_thread

from mcparr.db import DB_FILE, JOURNAL_PRUNE_KEY, Database, DatabaseError
from mcparr.files import FileTooLargeError, read_regular
from mcparr.health import Health, Severity
from mcparr.safety.masker import Literal, declare_for_call, declaring

if TYPE_CHECKING:
    from mcparr.writes.lease import Lease

_log = logging.getLogger("mcparr.writes.journal")

KEY_FILE: Final = "journal.key"
HEAD_FILE: Final = "journal.head"
GENESIS: Final = "0" * 64
WITHHELD: Final = "[withheld]"
HELD_REMOVED: Final = "held_value_removed"

_KEY_BYTES: Final = 32
_MAX_HEAD_BYTES: Final = 4096
LOCK_SECONDS: Final = 5.0
# The row written to see whether the database takes a write again.
_PROBE_KEY: Final = "journal_probe"
# ``verify``'s copy of a database a crash left: the folder's name and what may be in it.
_COPY_PREFIX: Final = "mcparr-journal-verify-"
_COPY_NAME: Final = re.compile(rf"{_COPY_PREFIX}[a-z0-9_]{{8}}")
_COPY_FILES: Final = frozenset({DB_FILE, f"{DB_FILE}-wal", f"{DB_FILE}-shm"})

# A wall clock this far before the newest row is refused.
CLOCK_SLACK_SECONDS: Final = 5.0
# Free space on the data directory below which nothing is sent, and below which the owner is told.
MIN_FREE_BYTES: Final = 64 * 1024 * 1024
LOW_FREE_BYTES: Final = 256 * 1024 * 1024
# A change with no end is called unknown only when it is at least this old.
RECOVER_AFTER_SECONDS: Final = 300.0
RETENTION_DAYS: Final = 90
MIN_RETENTION_DAYS: Final = 30
MAX_RETENTION_DAYS: Final = 3650
# How long the caller of :meth:`Settler.settle` waits for the end of its change to be written.
# The write goes on behind it, and is retried.
SETTLE_CALL_SECONDS: Final = 15.0
# A removal larger than either of these waits for the owner.
LARGE_PRUNE_ROWS: Final = 1000
LARGE_PRUNE_SHARE: Final = 10  # one in this many rows
# A smaller journal than this is not held to the share.
SHARE_APPLIES_FROM_ROWS: Final = 100
# A settle that could not be written is tried again this often, for this long.
SETTLE_EVERY_SECONDS: Final = 5.0
# A row written this long after what it tells of says when that was.
_LATE_SECONDS: Final = 2.0
SETTLE_GIVE_UP_SECONDS: Final = 600.0

OUTCOMES: Final = ("applied", "failed", "drift", "unknown", "applied_unverified")
# The events a caller records with ``record``. The others have a method of their own.
RECORDED_EVENTS: Final = (
    "asked",  # a question was shown to a person
    "declined",
    "cancelled",
    "timed_out",
    "refused",
    "config",
    "start",
)
# What a ``reconciled`` row's outcome may be for it to close an ``unknown`` change: none (a read
# or the owner's look), or a late ``applied``. A late failure stays for the owner to look at.
_REVIEWS: Final = (None, "applied")

HEALTH_JOURNAL: Final = "writes:journal"
HEALTH_LOCK: Final = "writes:locked"
HEALTH_CLOCK: Final = "writes:clock"
HEALTH_DISK: Final = "writes:disk"
HEALTH_PRUNE: Final = "writes:prune"
HEALTH_UNKNOWN: Final = "writes:unknown"

LOCKED_MESSAGE: Final = "writes are locked: the journal does not match its head file"
UNWRITABLE_MESSAGE: Final = "not sent: MCParr cannot write its journal"
FULL_MESSAGE: Final = (
    "not sent: the disk that holds MCParr's data is full. Free some space, and MCParr then goes"
    " on by itself."
)
CLOCK_MESSAGE: Final = "the clock is earlier than the journal's newest row"

_COLUMNS: Final = (
    "id",
    "time",
    "attempt",
    "process",
    "epoch",
    "event",
    "outcome",
    "token_id",
    "tier",
    "client",
    "address",
    "tool",
    "instance",
    "class",
    "target",
    "target_ref",
    "plan",
    "fingerprint",
    "confirmed_by",
    "latency_ms",
    "status",
    "detail",
    "prev",
    "mac",
)
_SELECT: Final = f"SELECT {', '.join(_COLUMNS)} FROM journal"  # noqa: S608 - fixed names
_INSERT: Final = (
    f"INSERT INTO journal ({', '.join(_COLUMNS)})"  # noqa: S608 - fixed names
    f" VALUES ({', '.join('?' * len(_COLUMNS))})"
)
_HEX64: Final = re.compile(r"[0-9a-f]{64}")
_ATTEMPT: Final = re.compile(r"[0-9a-f]{32}")
_TARGET_REF: Final = re.compile(r"[0-9a-f]{32}")
_FINGERPRINT: Final = re.compile(r"[0-9a-f]{16,128}")
_WORD: Final = re.compile(r"[A-Za-z0-9_.:-]{1,64}")
# The longest each free text is kept, after masking.
_LENGTHS: Final = {
    "client": 100,
    "tool": 100,
    "instance": 100,
    "target": 500,
    "plan": 8000,  # holds the title of every item of a change; a cut row says so
    "detail": 1000,
}


class Code(Enum):
    """Why the journal refuses."""

    LOCKED = "locked"
    BROKEN = "broken"
    NO_KEY = "no_key"
    UNWRITABLE = "unwritable"
    CLOCK = "clock"
    LEASE = "lease"
    UNREAD = "unread"
    DISK = "disk"
    ATTEMPT = "attempt"
    CHECK = "check"
    ENTRY = "entry"


class Refused(Exception):
    """Nothing was recorded, so nothing may be sent. ``code`` says why; the text never holds a
    value from the journal or from an app."""

    def __init__(self, code: Code, message: str) -> None:
        super().__init__(message)
        self.code = code


class Problem(Enum):
    """What is wrong with the journal or its files, in words for the owner."""

    # The head file against the database: each locks changes until the owner acknowledges.
    HEAD_MISSING = "the file journal.head is missing"
    HEAD_UNREADABLE = "the file journal.head cannot be read"
    HEAD_PAST = "the database is older than the record of changes, as after a restored backup"
    HEAD_OLD = "the file journal.head is older than the database, as after an old copy was put back"
    HEAD_DIFFERS = "the file journal.head does not belong to this database, as after mixed backups"
    # The key and the chain: no acknowledgement clears these.
    NO_KEY = "the file journal.key is missing or cannot be read"
    BAD_ANCHOR = "the note of which old changes were removed was altered"
    BAD_ROW = "a row in the record of changes was altered or removed"


_HEAD_PROBLEMS: Final = frozenset(
    {
        Problem.HEAD_MISSING,
        Problem.HEAD_UNREADABLE,
        Problem.HEAD_PAST,
        Problem.HEAD_OLD,
        Problem.HEAD_DIFFERS,
    }
)

_CONFIRM: Final = "If you restored a backup on purpose, confirm the restore on the Journal page."
_PUT_BACK: Final = (
    "Put the file back. If you restored a backup on purpose, confirm the restore on the Journal"
    " page."
)
_GOOD_BACKUP: Final = "Restore a backup of the data folder from before this happened."
# What the owner can do about each problem.
_ADVICE: Final = {
    Problem.HEAD_MISSING: _PUT_BACK,
    Problem.HEAD_UNREADABLE: _PUT_BACK,
    Problem.HEAD_PAST: _CONFIRM,
    Problem.HEAD_OLD: _CONFIRM,
    Problem.HEAD_DIFFERS: _CONFIRM,
    Problem.NO_KEY: "Put the file back.",
    Problem.BAD_ANCHOR: _GOOD_BACKUP,
    Problem.BAD_ROW: _GOOD_BACKUP,
}
_STILL_READS: Final = "Reading works as before, and changes are refused."
_CANNOT_WRITE: Final = (
    f"MCParr cannot write its record of changes. {_STILL_READS} Check the free space and the"
    " permissions of the data folder."
)
_CLOCK_HEALTH: Final = (
    "The clock is earlier than the time of the last recorded change."
    f" {_STILL_READS} Set the clock right."
)
_DISK_FULL: Final = (
    f"The disk that holds MCParr's data is almost full. {_STILL_READS} Free some space."
)
_DISK_WRITE_FAILED: Final = (
    "The disk that holds MCParr's data is full, so MCParr cannot write its record of changes."
    f" {_STILL_READS} Free some space, and MCParr then goes on by itself."
)
_DISK_LOW: Final = (
    "The disk that holds MCParr's data is getting full. Free some space, or changes will be"
    " refused."
)


@dataclass(frozen=True)
class Head:
    id: int
    mac: str


@dataclass(frozen=True)
class Report:
    """What a walk of the chain and a look at the head file found."""

    rows: int
    removed: int
    newest: Head
    head: Head | None
    problem: Problem | None = None
    bad_row: int | None = None
    # One row past the head, as a crash between the two writes leaves it.
    behind: bool = False

    @property
    def empty(self) -> bool:
        return self.rows == 0 and self.removed == 0

    def advice(self) -> str:
        """What a problem means for the owner and what to do about it."""
        return "" if self.problem is None else f"{_STILL_READS} {_ADVICE[self.problem]}"

    def explanation(self) -> str:
        """The problem as the health message says it: no path, number or time."""
        if self.problem is None:
            return ""
        what = self.problem.value
        text = f"{what[0].upper()}{what[1:]}. {self.advice()}"
        if self.problem in (Problem.BAD_ROW, Problem.BAD_ANCHOR):
            text = f"{text} The command `mcparr journal verify` shows more."
        return text

    def refusal(self) -> Refused:
        if self.problem in _HEAD_PROBLEMS:
            return Refused(Code.LOCKED, LOCKED_MESSAGE)
        if self.problem is Problem.NO_KEY:
            return Refused(Code.NO_KEY, f"writes are refused: {Problem.NO_KEY.value}")
        where = "" if self.bad_row is None else f" at row {self.bad_row}"
        return Refused(Code.BROKEN, f"writes are refused: the journal fails its check{where}")


@dataclass(frozen=True, kw_only=True)
class Entry:
    """What a row says of a change. Free text is masked before it is stored.

    ``declared`` are the values the call that made the entry knew to be sensitive (see
    :attr:`mcparr.writes.spec.Plan.declared`). The journal masks the entry with exactly these,
    whoever writes it and whenever, in a call or outside one. They are never stored. An entry
    with a ``target``, a ``plan`` or ``items`` has to say them, ``()`` where there are none."""

    token_id: str | None = None
    tier: str | None = None
    client: str | None = None
    address: str | None = None
    tool: str | None = None
    instance: str | None = None
    action_class: str | None = None
    target: str | None = None
    # The caller's own digest of the target, 32 lower-case hex, by which the limits count. It is
    # stored as given or the row is refused.
    target_ref: str | None = None
    plan: str | None = None
    # The titles of what the change takes, stored after ``plan`` in its column.
    items: tuple[str, ...] = ()
    fingerprint: str | None = None
    confirmed_by: str | None = None
    latency_ms: int | None = None
    status: int | None = None
    detail: str | None = None
    declared: tuple[Literal, ...] | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        said = self.target is not None or self.plan is not None or bool(self.items)
        if said and self.declared is None:
            raise TypeError("an entry with a target, a plan or items says what was declared")


# An item that ends where a value would start, or starts as the value of a name before it.
_FIRST_HALF: Final = re.compile(
    r"""[:=]\s*(?:(?:bearer|basic|digest|token|apikey)\b)?\s*["']?\s*$""", re.IGNORECASE
)
_SECOND_HALF: Final = re.compile(r"\s*[:=]")
_PROBE: Final = "zq7probe"
# What a row keeps free to say that its plan was cut.
_CUT_ROOM: Final = 40


def _opens(item: str, mask: Callable[[str], str]) -> bool:
    """Whether ``item`` leaves a name open, so that what follows it would be hidden as its value
    if the two were one text: the next item is then withheld."""
    if _FIRST_HALF.search(item):
        return True
    return mask(item) == item and _PROBE not in mask(f"{item} {_PROBE}")


def _with_items(plan: str, items: list[str], room: int) -> str:
    """``plan`` and then ``items`` within ``room`` characters. What does not fit is left out, an
    item whole, and the row says so."""
    whole = f"{plan}; items: {' | '.join(items)}" if items else plan
    if len(whole) <= room:
        return whole
    if not items:
        return f"{plan[: room - _CUT_ROOM]} [cut]"
    text = plan[: room - _CUT_ROOM]
    for index, item in enumerate(items):
        longer = f"{text}{' | ' if index else '; items: '}{item}"
        if len(longer) > room - _CUT_ROOM:
            return f"{text} [cut: {len(items) - index} more items]"
        text = longer
    return f"{text} [cut]"


@dataclass(frozen=True)
class PruneResult:
    removed: int
    # True when the removal was large and waits for the owner: nothing was removed.
    held: bool = False


# A caller's own check, run inside the transaction that records a change about to be sent: it
# reads what it counts from the open connection, and returns why the change is refused, or None.
type Check = Callable[[sqlite3.Connection], str | None]


def new_attempt() -> str:
    """The id that groups the rows of one change."""
    return secrets.token_hex(16)


def process_name() -> str:
    """A name for this process, unlike that of any other, also across containers."""
    return f"{os.getpid()}-{int(time.time())}-{secrets.token_hex(8)}"


# --- the chain ---------------------------------------------------------------------------------


def _canonical(values: dict[str, object]) -> str:
    return json.dumps(values, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _mac(key: bytes, label: str, prev: str, values: dict[str, object]) -> str:
    text = f"{label}{prev}{_canonical(values)}"
    return hmac.new(key, text.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()


def _row_mac(key: bytes, row: dict[str, object]) -> str:
    values = {name: value for name, value in row.items() if name != "mac"}
    return _mac(key, "row", str(row["prev"]), values)


def _anchor_mac(key: bytes, through_id: int, last: str, count: int, through_time: float) -> str:
    values: dict[str, object] = {"through_id": through_id, "count": count, "time": through_time}
    return _mac(key, "anchor", last, values)


def _sealed(key: bytes, row: dict[str, object]) -> bool:
    """Whether the row's ``mac`` is the one its columns give. A column of a type no row of
    MCParr's has (a blob) is a row that was altered."""
    try:
        return isinstance(row["mac"], str) and hmac.compare_digest(
            row["mac"].encode("utf-8", "surrogatepass"), _row_mac(key, row).encode()
        )
    except (TypeError, ValueError):
        return False


def _rows(conn: sqlite3.Connection, where: str = "", *args: object) -> Iterator[dict[str, object]]:
    for row in conn.execute(f"{_SELECT} {where} ORDER BY id", args):
        yield dict(zip(_COLUMNS, row, strict=True))


def _anchor(conn: sqlite3.Connection) -> tuple[object, object, object, object, object] | None:
    found: tuple[object, object, object, object, object] | None = conn.execute(
        "SELECT through_id, hash, count, through_time, mac FROM journal_anchor WHERE id = 1"
    ).fetchone()
    return found


def _has_tables(conn: sqlite3.Connection) -> bool:
    found = conn.execute(
        "SELECT COUNT(*) FROM sqlite_master WHERE type = 'table'"
        " AND name IN ('journal', 'journal_anchor')"
    ).fetchone()
    return bool(found[0] == 2)


def _walk(conn: sqlite3.Connection | None, key: bytes | None, *, whole: bool = True) -> Report:
    """The chain alone: the newest row, and the first thing wrong with what leads to it. Not
    ``whole``, only the newest row's own seal is looked at, and no row is counted."""
    empty = Report(rows=0, removed=0, newest=Head(0, GENESIS), head=None)
    if conn is None or not _has_tables(conn):
        return empty
    anchor = _anchor(conn)
    count = (
        conn.execute("SELECT COUNT(*) FROM journal").fetchone()[0]
        if whole
        else conn.execute("SELECT EXISTS (SELECT 1 FROM journal)").fetchone()[0]
    )
    if anchor is None and count == 0:
        return empty
    last = conn.execute("SELECT id, mac FROM journal ORDER BY id DESC LIMIT 1").fetchone()
    newest = Head(last[0], str(last[1])) if last is not None else Head(0, GENESIS)
    report = Report(rows=count, removed=0, newest=newest, head=None)
    if key is None:
        return dataclasses.replace(report, problem=Problem.NO_KEY)
    prev, through, removed = GENESIS, 0, 0
    if anchor is not None:
        through_id, last_hash, anchored, through_time, mac = anchor
        if not (
            isinstance(through_id, int)
            and isinstance(last_hash, str)
            and isinstance(anchored, int)
            and isinstance(through_time, float)
            and count > 0
            and mac == _anchor_mac(key, through_id, last_hash, anchored, through_time)
        ):
            return dataclasses.replace(report, problem=Problem.BAD_ANCHOR)
        prev, through, removed = last_hash, through_id, anchored
    report = dataclasses.replace(report, removed=removed)
    if not whole:
        for row in _rows(conn, "WHERE id = ?", newest.id):
            if not _sealed(key, row):
                return dataclasses.replace(report, problem=Problem.BAD_ROW, bad_row=newest.id)
        return report
    for row in _rows(conn):
        identifier = int(str(row["id"]))
        if row["prev"] != prev or identifier <= through or not _sealed(key, row):
            return dataclasses.replace(report, problem=Problem.BAD_ROW, bad_row=identifier)
        prev, through = str(row["mac"]), identifier
    return report


def _compare(
    conn: sqlite3.Connection | None, report: Report, head: Head | Problem | None
) -> Report:
    """``report`` with what the head file says of the newest row."""
    if isinstance(head, Head):
        report = dataclasses.replace(report, head=head)
    if report.problem is not None:
        return report
    newest = report.newest
    if head is None:
        return report if report.empty else dataclasses.replace(report, problem=Problem.HEAD_MISSING)
    if isinstance(head, Problem):
        return dataclasses.replace(report, problem=head)
    if head == newest:
        return report
    problem = Problem.HEAD_DIFFERS
    if head.id > newest.id:
        problem = Problem.HEAD_PAST
    elif newest.id == head.id + 1 and conn is not None:
        row = conn.execute("SELECT prev FROM journal WHERE id = ?", (newest.id,)).fetchone()
        if row is not None and row[0] == head.mac:
            return dataclasses.replace(report, behind=True)
    elif newest.id > head.id + 1:
        problem = Problem.HEAD_OLD
    return dataclasses.replace(report, problem=problem)


def _inspect(
    conn: sqlite3.Connection | None, data_dir: Path, *, whole: bool = True
) -> tuple[Report, bytes | None]:
    key = _read_key(data_dir)
    return _compare(conn, _walk(conn, key, whole=whole), _read_head(data_dir)), key


# --- the files ---------------------------------------------------------------------------------


def _is_full(error: Exception) -> bool:
    """Whether a write failed for want of room. SQLite says SQLITE_IOERR_SHMSIZE where it cannot
    size its shared file on opening."""
    if isinstance(error, OSError):
        return error.errno in (errno.ENOSPC, errno.EDQUOT)
    return str(error).endswith(("SQLITE_FULL", "SQLITE_IOERR_SHMSIZE"))


def _private(info: os.stat_result) -> None:
    if info.st_mode & 0o077:
        raise PermissionError("readable by others")


def _read_key(data_dir: Path) -> bytes | None:
    """The key, or None where there is none that can be used."""
    try:
        raw = read_regular(data_dir / KEY_FILE, _KEY_BYTES, check=_private)
    except (OSError, FileTooLargeError):
        return None
    return raw if len(raw) == _KEY_BYTES else None


def _read_head(data_dir: Path) -> Head | Problem | None:
    """What the head file says, None where there is none, or that it cannot be read."""
    try:
        raw = read_regular(data_dir / HEAD_FILE, _MAX_HEAD_BYTES)
        found = json.loads(raw)
    except FileNotFoundError:
        return None
    except (OSError, ValueError, RecursionError):
        return Problem.HEAD_UNREADABLE
    if isinstance(found, dict) and set(found) == {"id", "mac"}:
        identifier, mac = found["id"], found["mac"]
        if type(identifier) is int and identifier >= 0 and _HEX64.fullmatch(str(mac)):
            return Head(identifier, str(mac))
    return Problem.HEAD_UNREADABLE


def _write_temp(data_dir: Path, name: str, content: bytes) -> Path:
    """``content`` written and fsynced in a new ``0600`` file beside ``name``."""
    fd, temp = tempfile.mkstemp(prefix=f".{name}.", dir=data_dir)
    path = Path(temp)
    try:
        with os.fdopen(fd, "wb") as handle:
            os.fchmod(handle.fileno(), 0o600)
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
    except BaseException:
        path.unlink(missing_ok=True)
        raise
    return path


def _sync_directory(data_dir: Path) -> None:
    fd = os.open(data_dir, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _write_head(data_dir: Path, head: Head) -> None:
    content = json.dumps({"id": head.id, "mac": head.mac}).encode()
    temp = _write_temp(data_dir, HEAD_FILE, content)
    try:
        os.replace(temp, data_dir / HEAD_FILE)
    finally:
        temp.unlink(missing_ok=True)
    _sync_directory(data_dir)


def _make_key(data_dir: Path) -> bytes:
    """A new key, never over one that is there. The caller holds the directory's lock. Moved into
    place rather than linked, so that a filesystem with no hard links works."""
    target = data_dir / KEY_FILE
    if os.path.lexists(target):
        raise OSError("a journal key that cannot be used is in the way")
    temp = _write_temp(data_dir, KEY_FILE, secrets.token_bytes(_KEY_BYTES))
    try:
        os.replace(temp, target)
    finally:
        temp.unlink(missing_ok=True)
    _sync_directory(data_dir)
    key = _read_key(data_dir)
    if key is None:
        raise OSError("the journal key cannot be read back")
    return key


@contextlib.contextmanager
def _directory_lock(
    data_dir: Path, *, shared: bool = False, wait: float | None = None
) -> Iterator[None]:
    """A lock on the data directory itself, so it makes no file. The kernel drops it when its
    process ends."""
    fd = os.open(data_dir, os.O_RDONLY)
    try:
        deadline = time.monotonic() + (LOCK_SECONDS if wait is None else wait)
        while True:
            try:
                fcntl.flock(fd, (fcntl.LOCK_SH if shared else fcntl.LOCK_EX) | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise Refused(Code.UNWRITABLE, UNWRITABLE_MESSAGE) from None
                time.sleep(0.02)
        yield
    finally:
        os.close(fd)


def verify(data_dir: Path) -> Report:
    """Walk the chain and compare the head file, changing and creating nothing in the data
    directory. Raises DatabaseError where the database cannot be read, OSError where the
    directory cannot."""
    _remove_left_copies()
    with _directory_lock(data_dir, shared=True):
        path = data_dir / DB_FILE
        if not path.exists():
            return _inspect(None, data_dir)[0]
        if not stat.S_ISREG(path.stat().st_mode):
            raise DatabaseError(f"{DB_FILE} is not a regular file")
        wal, shm = (path.with_name(f"{DB_FILE}{suffix}") for suffix in ("-wal", "-shm"))
        # With no write-ahead file no process has the database open, and SQLite is told so, or it
        # would make its side files to read it.
        if not wal.exists():
            return _verify_at(path, data_dir, "&immutable=1")
        if shm.exists():
            return _verify_at(path, data_dir, "")
        # A crash left the write-ahead file alone, and reading it would make the other side
        # file: a private copy of the two is read instead.
        with _private_copy(path, wal) as copy:
            return _verify_at(copy, data_dir, "")


# --- verify's private copy ---------------------------------------------------------------------


@contextlib.contextmanager
def _private_copy(*sources: Path) -> Iterator[Path]:
    """The first of ``sources`` as copied, with the others beside it, into a ``0700`` folder of
    the system's temporary folder, in ``0600`` files. Raises DatabaseError, naming that folder,
    where it cannot be used."""
    with contextlib.ExitStack() as opened:
        read = [(source.name, opened.enter_context(source.open("rb"))) for source in sources]
        where = "the temporary folder"
        try:
            temp = tempfile.gettempdir()
            where = f"{where} {temp}"
            folder, fd = _new_copy_folder(Path(temp))
            opened.callback(os.close, fd)
            opened.callback(shutil.rmtree, folder, ignore_errors=True)
            for name, source in read:
                flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL
                with os.fdopen(os.open(folder / name, flags, 0o600), "wb") as target:
                    shutil.copyfileobj(source, target)
        except OSError as error:
            raise DatabaseError(
                f"the database cannot be copied to {where} to be read: {type(error).__name__}"
            ) from None
        yield folder / sources[0].name


def _new_copy_folder(temp: Path) -> tuple[Path, int]:
    """A new folder for a copy, and the lock on it that says it is in use."""
    for _ in range(3):
        folder = Path(tempfile.mkdtemp(prefix=_COPY_PREFIX, dir=temp))
        with contextlib.suppress(FileNotFoundError):
            fd = os.open(folder, os.O_RDONLY)
            fcntl.flock(fd, fcntl.LOCK_EX)
            # Another verify may have taken it for a left one before the lock was held.
            if folder.exists():
                return folder, fd
            os.close(fd)
    raise FileNotFoundError("the folder for the copy was removed")


def _remove_left_copies() -> None:
    """Remove the copies that a killed verify left. Best done: what cannot be stays."""
    with contextlib.suppress(OSError):
        for folder in Path(tempfile.gettempdir()).glob(f"{_COPY_PREFIX}*"):
            with contextlib.suppress(OSError):
                _remove_left_copy(folder)


def _remove_left_copy(folder: Path) -> None:
    """Remove ``folder`` only if it is surely a copy of MCParr's that no one is using: its name,
    this user's own folder and no link, nothing in it but the copy, and no lock held."""
    if not _COPY_NAME.fullmatch(folder.name):
        return
    fd = os.open(folder, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        if os.fstat(fd).st_uid != os.getuid():
            return
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        names = os.listdir(folder)
        if set(names) <= _COPY_FILES:
            for name in names:
                (folder / name).unlink()
            folder.rmdir()
    finally:
        os.close(fd)


def _verify_at(path: Path, data_dir: Path, option: str) -> Report:
    uri = f"{path.resolve().as_uri()}?mode=ro{option}"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=LOCK_SECONDS)
        try:
            conn.text_factory = _text
            conn.execute("BEGIN")
            return _inspect(conn, data_dir)[0]
        finally:
            conn.close()
    except sqlite3.Error as error:
        name = getattr(error, "sqlite_errorname", "") or type(error).__name__
        raise DatabaseError(f"database cannot be read: {name}") from None


def _encodable(text: str) -> str:
    """``text`` with what UTF-8 cannot hold (a lone surrogate, which an app's JSON may carry)
    replaced, so that SQLite takes it."""
    return text.encode("utf-8", "replace").decode("utf-8")


def _text(raw: bytes) -> str:
    """A stored text, whatever bytes a hand edit put there: it then fails the chain."""
    return raw.decode("utf-8", "surrogateescape")


# --- the journal -------------------------------------------------------------------------------


class Journal:
    """The journal of one data directory, as one process writes it.

    ``mask`` masks a free text as MCParr's records do, and ``holds`` says whether a text holds a
    value MCParr holds. Where either is not given, every outside text is withheld.
    """

    def __init__(
        self,
        db: Database,
        *,
        process: str | None = None,
        health: Health | None = None,
        mask: Callable[[str], str] | None = None,
        holds: Callable[[str], bool] | None = None,
        split: Callable[[Sequence[str]], bool] | None = None,
        wall: Callable[[], float] = time.time,
        disk_free: Callable[[Path], int] | None = None,
    ) -> None:
        self.db = db
        self.data_dir = db.path.parent
        self.process = process or process_name()
        self.health = health if health is not None else Health()
        self._mask = mask
        self._split = split
        self._holds = holds
        self._wall = wall
        self._disk_free = disk_free or (lambda path: shutil.disk_usage(path).free)
        self._lock = threading.Lock()
        # How long this thread's call waits for each lock: see _waiting.
        self._waits = threading.local()
        # What this object's last walk of the chain found damaged, for :meth:`locked`.
        self._damage: Report | None = None
        # When each kind of write failure was last logged: a caller that tries again every few
        # seconds adds one line an hour, not one each time.
        self.monotonic: Callable[[], float] = time.monotonic
        self._unwritten: dict[str, float] = {}

    @contextlib.contextmanager
    def _waiting(self, wait: float | None) -> Iterator[None]:
        """While inside, this thread waits ``wait`` seconds for each lock: this journal's own,
        the directory's and the database's. None leaves the usual waits."""
        self._waits.seconds = wait
        try:
            yield
        finally:
            self._waits.seconds = None

    def _wait_seconds(self) -> float | None:
        found: float | None = getattr(self._waits, "seconds", None)
        return found

    @contextlib.contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        """A write transaction: it holds the database's write lock, so keep it short."""
        wait = self._wait_seconds()
        with self.db.transaction() if wait is None else self.db.transaction(busy=wait) as conn:
            conn.text_factory = _text
            yield conn

    @contextlib.contextmanager
    def _reading(self) -> Iterator[sqlite3.Connection]:
        """A read transaction, which holds no writer up."""
        wait = self._wait_seconds()
        with self.db.reading() if wait is None else self.db.reading(busy=wait) as conn:
            conn.text_factory = _text
            yield conn

    def _unchanged(self, conn: sqlite3.Connection, report: Report) -> None:
        """Raise unless the newest row and the head file are still those ``report``'s walk saw.
        Appends wait for the directory's lock, so only a change made by hand gets here."""
        last = conn.execute("SELECT id, mac FROM journal ORDER BY id DESC LIMIT 1").fetchone()
        newest = report.newest
        if (Head(last[0], str(last[1])) if last is not None else Head(0, GENESIS)) != newest:
            raise Refused(Code.BROKEN, "writes are refused: the journal changed while checked")
        unreadable = report.problem is Problem.HEAD_UNREADABLE
        if _read_head(self.data_dir) != (report.problem if unreadable else report.head):
            raise Refused(Code.LOCKED, LOCKED_MESSAGE)

    # --- reading -------------------------------------------------------------------------------

    def exists(self) -> bool:
        """Whether anything of a journal is there: a row, the key or the head file."""
        if (self.data_dir / KEY_FILE).exists() or (self.data_dir / HEAD_FILE).exists():
            return True
        with self._reading() as conn:
            found = conn.execute(
                "SELECT EXISTS (SELECT 1 FROM journal) OR EXISTS (SELECT 1 FROM journal_anchor)"
            ).fetchone()
        return bool(found[0])

    def rows(self, attempt: str | None = None) -> list[dict[str, object]]:
        """The stored rows, oldest first: all of them, or those of one attempt."""
        with self._reading() as conn:
            if attempt is None:
                return list(_rows(conn))
            return list(_rows(conn, "WHERE attempt = ?", attempt))

    def locked(self, *, wait: float | None = None) -> Refused | None:
        """Why the journal takes no change now, or None, without walking the chain: the key, the
        anchor, the head file against the newest row, that row's own seal and time, and what
        this object's last walk found damaged. It writes and creates nothing, keeps the health
        messages of the lock and the clock current with what it saw, and waits while another
        appends. A journal that cannot be read gives ``Code.UNWRITABLE``.

        It cannot see a row altered or removed below the newest since this object's last walk
        (or before any), nor whether the journal can be written, the lease is held or the disk
        has room. :meth:`append_sending` checks all of that: None is not leave to send.

        ``wait`` is how long it waits for each lock, in place of the usual seconds: for a caller
        that must not be held up. A journal that is busy longer counts as not read."""
        try:
            with (
                self._waiting(wait),
                _directory_lock(self.data_dir, shared=True, wait=wait),
                self._reading() as conn,
            ):
                report, key = _inspect(conn, self.data_dir, whole=False)
                behind = self._clock_behind(conn, self._wall())
            found = self._tell_lock(report, key)
            if found is not None:
                return found.refusal()
            if behind:
                return Refused(Code.CLOCK, f"not sent: {CLOCK_MESSAGE}")
        except Refused as error:
            return error
        except (DatabaseError, OSError, TypeError):
            # Asked again and again, so said once an hour.
            if self.monotonic() - self._unwritten.get("looked", -math.inf) >= 3600.0:
                _log.warning("the journal was not looked at", exc_info=True)
                self._unwritten["looked"] = self.monotonic()
            return Refused(Code.UNWRITABLE, UNWRITABLE_MESSAGE)
        return None

    def check(self) -> Report:
        """The check a server makes at its start: walk the chain, compare the head file, repair
        a head that a crash left one row behind, and tell the owner what is wrong, a disk that is
        low on space included."""
        self._look_at_disk()
        with self._writing() as (report, _key):
            self._try_writing_again()
            return report

    # --- appending -----------------------------------------------------------------------------

    def append_sending(
        self, attempt: str, entry: Entry, lease: Lease, *, check: Check | None = None
    ) -> int:
        """Record a change that is about to be sent, in one transaction that checks the writer
        lease, the journal, the clock, the disk and ``check``. Returns the lease's epoch, which
        :meth:`fence` wants. Raises Refused, and then nothing may be sent."""
        if not _ATTEMPT.fullmatch(attempt):
            raise Refused(Code.ATTEMPT, "not an attempt id")
        stored = self._stored(entry)
        epoch = 0

        def prepare(conn: sqlite3.Connection, now: float) -> dict[str, object]:
            nonlocal epoch
            held = lease.held_in(conn)
            if held is None:
                raise Refused(Code.LEASE, "not sent: this server does not hold the write lease")
            epoch = held
            self._check_disk()
            if conn.execute(
                "SELECT 1 FROM journal WHERE attempt = ? AND event <> 'asked'", (attempt,)
            ).fetchone():
                raise Refused(Code.ATTEMPT, "not sent: this attempt is already recorded")
            if check is not None:
                reason = check(conn)
                if not conn.in_transaction:
                    raise Refused(Code.CHECK, "not sent: the check ended the transaction")
                if reason is not None:
                    raise Refused(Code.CHECK, reason)
            return {**stored, "attempt": attempt, "epoch": held, "event": "sending"}

        try:
            self._append(prepare, sending=True, queue=LOCK_SECONDS)
        except _HeadNotWritten as failed:
            # The row is stored and nothing was sent: say so, if the disk lets us.
            with contextlib.suppress(Refused):
                detail = "not sent: the head file was not written"
                self._end(attempt, "failed", {"detail": detail})
            raise Refused(Code.UNWRITABLE, str(failed)) from None
        return epoch

    def fence(
        self,
        attempt: str,
        lease: Lease,
        epoch: int,
        *,
        wait: float | None = None,
        record: bool = True,
    ) -> bool:
        """The check again, right before the request leaves. False means: send nothing, the
        lease was lost, and the attempt is ended ``unknown``. A lease that cannot be read raises
        Refused (``Code.UNREAD``) and records nothing: send nothing, and settle the attempt as
        ``failed``, not sent. ``wait`` is how long the read of the lease waits for another
        writer, as for :meth:`Lease.still_held`. With ``record`` off nothing is written, for a
        caller on the event loop that records the end itself."""
        try:
            if lease.still_held(epoch, busy=wait):
                return True
        except DatabaseError:
            _log.exception("the write lease was not read")
            raise Refused(Code.UNREAD, "not sent: the write lease could not be read") from None
        if not record:
            return False
        with contextlib.suppress(Refused):
            self._end(attempt, "unknown", {"detail": "lease lost before the request was sent"})
        return False

    def settle(
        self,
        attempt: str,
        outcome: str,
        *,
        status: int | None = None,
        latency_ms: int | None = None,
        detail: str | None = None,
        declared: tuple[Literal, ...] = (),
    ) -> bool:
        """Record how a change that was recorded as ``sending`` ended. A real outcome that comes
        after the attempt was ended ``unknown`` is added as a ``reconciled`` row. True when the
        outcome is in the journal; False when the attempt has another end, which stays. It needs
        no lease: what happened is recorded by whoever saw it."""
        if outcome not in OUTCOMES:
            raise ValueError("not an outcome")
        extra = self._stored(
            Entry(status=status, latency_ms=latency_ms, detail=detail, declared=declared)
        )
        return self._end(attempt, outcome, extra) is not _Ended.OTHER

    def _end(self, attempt: str, outcome: str, extra: dict[str, object]) -> _Ended:
        """The row that ends an attempt. ``extra`` is stored as it is given."""
        ended = _Ended.THERE

        def prepare(conn: sqlite3.Connection, now: float) -> dict[str, object] | None:
            nonlocal ended
            found = list(_rows(conn, "WHERE attempt = ?", attempt))
            sent = [row for row in found if row["event"] == "sending"]
            if not sent:
                raise Refused(Code.ATTEMPT, "nothing was recorded as sent for this attempt")
            ends = [row for row in found if row["event"] in ("settled", "reconciled")]
            if any(row["outcome"] == outcome for row in ends):
                return None
            event = "settled"
            if ends:
                # Only an ``unknown`` end, reviewed or not, takes a later outcome, and one only.
                if any(row["outcome"] not in (None, "unknown") for row in ends):
                    ended = _Ended.OTHER
                    return None
                event = "reconciled"
                closed = any(
                    row["event"] == "reconciled" and row["outcome"] is None for row in ends
                )
                if closed and outcome != "applied":
                    _log.warning(
                        "a change already closed as looked at turned out %s: %s", outcome, attempt
                    )
                else:
                    _log.warning(
                        "an outcome arrived after its change was ended unknown: %s", outcome
                    )
            ended = _Ended.WRITTEN
            return {
                **_carried(sent[0]),
                "status": extra.get("status"),
                "latency_ms": extra.get("latency_ms"),
                "detail": extra.get("detail"),
                "event": event,
                "outcome": outcome,
            }

        self._append(prepare)
        return ended

    def record(
        self, event: str, entry: Entry, *, attempt: str | None = None, wait: float | None = None
    ) -> None:
        """Record a question shown to a person (``asked``, with the attempt's id), a refusal, a
        declined prompt, a change of settings or a start. ``wait`` is as for :meth:`locked`."""
        if event not in RECORDED_EVENTS:
            raise ValueError("not an event a caller records")
        if event == "asked" and attempt is None:
            raise Refused(Code.ATTEMPT, "a question is recorded with its attempt's id")
        if attempt is not None and not _ATTEMPT.fullmatch(attempt):
            raise Refused(Code.ATTEMPT, "not an attempt id")
        row = {**self._stored(entry), "event": event, "attempt": attempt or new_attempt()}
        with self._waiting(wait):
            self._append(lambda conn, now: dict(row), queue=LOCK_SECONDS)

    def record_change(
        self,
        decide: Callable[[sqlite3.Connection], Entry | None],
        *,
        wait: float | None = None,
    ) -> bool:
        """Record a change of settings. ``decide`` runs inside the transaction that appends the
        row: it says what the row holds, or None where there is nothing to record, and may keep
        with it what it compared, so that one change is recorded once. False for None.

        ``wait`` is how long it waits for each lock, as for :meth:`locked`: past it the record
        is refused, and nothing is written."""

        def prepare(conn: sqlite3.Connection, now: float) -> dict[str, object] | None:
            entry = decide(conn)
            if entry is None:
                return None
            return {**self._stored(entry), "event": "config", "attempt": new_attempt()}

        with self._waiting(wait):
            return self._append(prepare)

    def record_takeover(
        self, epoch: int, *, wait: float | None = None, taken_at: float | None = None
    ) -> None:
        """Record that this process took the write lease from another. ``wait`` is as for
        :meth:`locked`. Where the row is written later than ``taken_at``, a wall time, it says
        when that was."""
        row: dict[str, object] = {"event": "lease", "epoch": epoch, "attempt": new_attempt()}
        if taken_at is not None and self._wall() - taken_at >= _LATE_SECONDS:
            when = datetime.fromtimestamp(taken_at, UTC).strftime("%Y-%m-%d %H:%M:%S UTC")
            row["detail"] = f"taken over at {when}"
        # A row that is stored counts, head file or not: a second try would write it twice.
        with self._waiting(wait), contextlib.suppress(_HeadNotWritten):
            self._append(lambda conn, now: dict(row))

    def look_again(self, *, wait: float | None = None) -> None:
        """Where a write failed, see whether one works now, and if so take the message down.
        ``wait`` is as for :meth:`locked`."""
        with self._waiting(wait):
            self._try_writing_again()

    def reconcile(self, attempt: str, *, detail: str) -> bool:
        """Close an ``unknown`` change: a later read found what was planned (``detail``), or the
        owner looked at it. False if the attempt is not an open unknown one."""
        return self._close(attempt, self._stored(Entry(detail=detail))["detail"])

    def _close(self, attempt: str, detail: object) -> bool:
        def prepare(conn: sqlite3.Connection, now: float) -> dict[str, object] | None:
            found = list(_rows(conn, "WHERE attempt = ?", attempt))
            events = {(row["event"], row["outcome"]) for row in found}
            closed = any(("reconciled", outcome) in events for outcome in _REVIEWS)
            if ("settled", "unknown") not in events or closed:
                return None
            sent = next(row for row in found if row["event"] == "sending")
            return {**_carried(sent), "detail": detail, "event": "reconciled"}

        return self._append(prepare)

    def tell_unknown(self) -> None:
        """Bring ``writes:unknown`` up to date with what the journal holds."""
        self._tell_unknown()

    def mark_reviewed(self, attempt: str) -> bool:
        """The owner has looked at an ``unknown`` change, so it may be removed with age."""
        return self._close(attempt, "reviewed by the owner")

    def recover(self) -> int:
        """End as ``unknown`` every change that was recorded as sent and never ended, whose
        process is gone: not this one, not the holder of the write lease, and the row at least
        five minutes old. Nothing is ever sent again. Returns how many."""
        with self._reading() as conn:
            now = self._wall()
            lease = conn.execute("SELECT holder, expires FROM writes_lease WHERE id = 1").fetchone()
            open_rows = list(
                _rows(
                    conn,
                    "WHERE event = 'sending' AND attempt NOT IN"
                    " (SELECT attempt FROM journal WHERE event = 'settled')",
                )
            )
        ended = 0
        for row in open_rows:
            written = row["time"]
            if row["process"] == self.process or not isinstance(written, float):
                continue
            if lease is not None and lease[0] == row["process"] and _runs(lease[1], now):
                continue
            if now - written < RECOVER_AFTER_SECONDS:
                continue
            stopped: dict[str, object] = {"detail": "the server stopped"}
            if self._end(str(row["attempt"]), "unknown", stopped) is _Ended.WRITTEN:
                ended += 1
        self._tell_unknown()
        return ended

    def acknowledge_restore(self, by: str) -> None:
        """The owner says a backup was restored on purpose: record it, with the head that was
        and the head that is, and unlock. Only a head that does not match can be acknowledged:
        a missing key or a broken chain stays."""
        who = self._stored(Entry(client=by))["client"]
        with self._lock, _directory_lock(self.data_dir):
            try:
                with self._reading() as conn:
                    report, key = _inspect(conn, self.data_dir)
                    if report.problem is None:
                        self._damage = None  # the whole chain was just walked, and held
                        raise Refused(Code.LOCKED, "there is nothing to acknowledge")
                    if report.problem not in _HEAD_PROBLEMS:
                        raise report.refusal()
                    # A problem of the head is found only over a chain that held. An empty
                    # journal needs no key to hold, and recording this does.
                    if key is None:
                        raise dataclasses.replace(report, problem=Problem.NO_KEY).refusal()
                    old = report.head
                    was = "none" if old is None else f"row {old.id} {old.mac}"
                    row: dict[str, object] = {
                        "event": "restore_ack",
                        "attempt": new_attempt(),
                        "client": who,
                        "detail": f"the head was {was}; the database ends at row "
                        f"{report.newest.id} {report.newest.mac}",
                    }
                with self._transaction() as conn:
                    self._unchanged(conn, report)
                    head = self._insert(conn, key, report.newest, row, self._wall())
                # The chain held as a whole, or there would be nothing to acknowledge.
                self._damage = None
                _write_head(self.data_dir, head)
            except (DatabaseError, OSError) as error:
                raise self._unwritable(error) from None
        self.health.clear(HEALTH_LOCK)

    # --- removal by age ------------------------------------------------------------------------

    def prune(self, *, days: int = RETENTION_DAYS, allow_large: bool = False) -> PruneResult:
        """Remove the longest run of oldest rows made of whole attempts, each older than
        ``days`` and finished. An attempt with no end, or ended ``unknown`` and not reviewed,
        stays, and so does everything after it. A large removal waits for the owner
        (``allow_large``). Raises Refused where the journal or the clock cannot be trusted."""
        if not MIN_RETENTION_DAYS <= days <= MAX_RETENTION_DAYS:
            raise ValueError("retention is 30 to 3650 days")
        with self._writing() as (report, key):
            if report.problem is not None:
                raise report.refusal()
            if report.behind or report.empty or key is None:
                return PruneResult(0)
            try:
                with self._reading() as conn:
                    now = self._wall()
                    if self._clock_behind(conn, now):
                        raise self._clock_refusal()
                    through = _removable(conn, now - days * 86_400)
                    if through is None:
                        self.health.clear(HEALTH_PRUNE)  # nothing old waits any more
                        return PruneResult(0)
                    last_mac, last_time = conn.execute(
                        "SELECT mac, time FROM journal WHERE id = ?", (through,)
                    ).fetchone()
                    count = conn.execute(
                        "SELECT COUNT(*) FROM journal WHERE id <= ?", (through,)
                    ).fetchone()[0]
                large = count > LARGE_PRUNE_ROWS or (
                    report.rows >= SHARE_APPLIES_FROM_ROWS
                    and count * LARGE_PRUNE_SHARE > report.rows
                )
                if large and not allow_large:
                    self.health.set(
                        HEALTH_PRUNE,
                        Severity.WARNING,
                        "Old changes were not removed from the record: there are so many that"
                        " they wait for your confirmation on the Journal page.",
                    )
                    return PruneResult(0, held=True)
                total = report.removed + count
                anchor = (
                    through,
                    last_mac,
                    total,
                    last_time,
                    _anchor_mac(key, through, last_mac, total, last_time),
                )
                with self._transaction() as conn:
                    self._unchanged(conn, report)
                    conn.execute(
                        "INSERT OR REPLACE INTO journal_anchor"
                        " (id, through_id, hash, count, through_time, mac)"
                        " VALUES (1, ?, ?, ?, ?, ?)",
                        anchor,
                    )
                    row: dict[str, object] = {
                        "event": "prune",
                        "attempt": new_attempt(),
                        "detail": f"removed {count} rows through row {through}",
                    }
                    head = self._insert(conn, key, report.newest, row, now)
                    conn.execute(
                        "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                        (JOURNAL_PRUNE_KEY, str(through)),
                    )
                    conn.execute("DELETE FROM journal WHERE id <= ?", (through,))
                    conn.execute("DELETE FROM meta WHERE key = ?", (JOURNAL_PRUNE_KEY,))
                _write_head(self.data_dir, head)
            except (DatabaseError, OSError) as error:
                raise self._unwritable(error) from None
        self.health.clear(HEALTH_PRUNE)
        return PruneResult(count)

    # --- inside --------------------------------------------------------------------------------

    @contextlib.contextmanager
    def _writing(
        self, *, whole: bool = True, queue: float | None = None
    ) -> Iterator[tuple[Report, bytes | None]]:
        """The one place that may write: this process's and the directory's lock held, the head
        repaired if a crash left it behind, and the owner told what is wrong."""
        wait = self._wait_seconds()
        # ``queue`` bounds the wait behind this process's other writers, for a row whose caller
        # can be told no. The end of a change has no bound: it must not be lost.
        patience = wait if wait is not None else queue
        if not self._lock.acquire(timeout=-1 if patience is None else patience):
            busy = "not sent: the journal was busy, so preview again"
            raise Refused(Code.UNWRITABLE, busy if wait is None else UNWRITABLE_MESSAGE)
        try:
            with _directory_lock(self.data_dir, wait=wait):
                yield self._look(whole=whole)
        except (DatabaseError, OSError) as error:
            raise self._unwritable(error) from None
        finally:
            self._lock.release()

    def _look(self, *, whole: bool) -> tuple[Report, bytes | None]:
        with self._reading() as conn:
            report, key = _inspect(conn, self.data_dir, whole=whole)
            if report.behind and not whole:
                # A head is repaired only over a chain that holds as a whole.
                whole = True
                report, key = _inspect(conn, self.data_dir)
            self._clock_behind(conn, self._wall())
        if report.behind and key is not None:
            row: dict[str, object] = {"event": "head_repaired", "attempt": new_attempt()}
            row["detail"] = f"the head was one row behind, at row {report.newest.id}"
            with self._transaction() as conn:
                self._unchanged(conn, report)
                # Before the commit, so that a crash leaves the head one row behind again.
                _write_head(self.data_dir, report.newest)
                head = self._insert(conn, key, report.newest, row, self._wall())
            _write_head(self.data_dir, head)
            report = dataclasses.replace(
                report, rows=report.rows + 1, newest=head, head=head, behind=False
            )
        if report.problem in (Problem.BAD_ROW, Problem.BAD_ANCHOR):
            self._damage = report
        elif whole and report.problem is not Problem.NO_KEY:
            self._damage = None
        self._tell_lock(report, key)
        return report, key

    def _tell_lock(self, report: Report, key: bytes | None) -> Report | None:
        """Set or clear the lock's message by what a look saw, and give what locks, or None.
        Damage that a walk found stays until a walk of the whole chain holds."""
        found = None
        if report.problem is not None:
            found = report
        elif key is None and os.path.lexists(self.data_dir / KEY_FILE):
            found = dataclasses.replace(report, problem=Problem.NO_KEY)
        elif self._damage is not None:
            found = self._damage
        if found is None:
            self.health.clear(HEALTH_LOCK)
        else:
            self.health.set(HEALTH_LOCK, Severity.ERROR, found.explanation())
        return found

    def _clock_behind(self, conn: sqlite3.Connection, now: float) -> bool:
        """Whether ``now`` is before the newest row by more than an ordinary correction. Every
        comparison of the two is this one, and it sets or clears the clock's message."""
        newest = conn.execute("SELECT MAX(time) FROM journal").fetchone()[0]
        if newest is not None and not isinstance(newest, float):
            return False  # a row edited by hand, which the walk reports
        behind = newest is not None and not now >= newest - CLOCK_SLACK_SECONDS
        if behind:
            self._clock_refusal()
        else:
            self.health.clear(HEALTH_CLOCK)
        return behind

    def _try_writing_again(self) -> None:
        """After a write that failed, see whether the database and the directory take one now,
        and if so take the message down: no change has to be recorded for that."""
        if not any(message.key == HEALTH_JOURNAL for message in self.health.messages()):
            return
        try:
            with self._transaction() as conn:
                conn.execute(
                    "INSERT OR REPLACE INTO meta (key, value) VALUES (?, ?)",
                    (_PROBE_KEY, str(self._wall())),
                )
            # A head file's size of new content, so that a full disk does not pass.
            _write_temp(self.data_dir, HEAD_FILE, bytes(_MAX_HEAD_BYTES)).unlink()
        except (DatabaseError, OSError) as error:
            self._unwritable(error)
        else:
            self.health.clear(HEALTH_JOURNAL)
            self._unwritten.clear()  # the next failure is a new one, and is logged

    def _append(
        self,
        prepare: Callable[[sqlite3.Connection, float], dict[str, object] | None],
        *,
        sending: bool = False,
        queue: float | None = None,
    ) -> bool:
        """Append the row ``prepare`` gives, or none where it gives None. ``prepare`` runs inside
        the transaction that inserts, and may raise Refused."""
        with self._writing(whole=sending, queue=queue) as (report, key):
            if report.problem is not None:
                raise report.refusal()
            if report.behind:
                raise Refused(Code.LOCKED, LOCKED_MESSAGE)
            clock = False
            with self._transaction() as conn:
                self._unchanged(conn, report)
                now = self._wall()
                if not math.isfinite(now):
                    raise self._clock_refusal()
                if sending:
                    clock = self._clock_behind(conn, now)
                if clock:
                    last = conn.execute(
                        "SELECT event FROM journal ORDER BY id DESC LIMIT 1"
                    ).fetchone()
                    if last[0] == "clock":
                        raise self._clock_refusal()
                    row: dict[str, object] | None = {"event": "clock", "attempt": new_attempt()}
                else:
                    row = prepare(conn, now)
                if row is None:
                    return False
                if key is None:
                    # Only a journal with no row comes here: rows with no key are refused above.
                    key = _make_key(self.data_dir)
                if report.head is None:
                    # So that a crash after the first row leaves the head one row behind.
                    _write_head(self.data_dir, report.newest)
                head = self._insert(conn, key, report.newest, row, now)
            try:
                _write_head(self.data_dir, head)
            except OSError as error:
                refused = self._unwritable(error)
                raise _HeadNotWritten(Code.UNWRITABLE, str(refused)) from None
            # An append works again.
            self.health.clear(HEALTH_JOURNAL)
            self._unwritten.clear()
            if clock:
                raise self._clock_refusal()
        return True

    def _insert(
        self,
        conn: sqlite3.Connection,
        key: bytes,
        newest: Head,
        values: dict[str, object],
        now: float,
    ) -> Head:
        row: dict[str, object] = dict.fromkeys(_COLUMNS)
        row.update(values)
        row["id"] = newest.id + 1
        row["time"] = float(now)
        row["process"] = self.process
        # After a removal the newest row is still there, so its mac is what the next one follows.
        row["prev"] = newest.mac
        row["mac"] = _row_mac(key, row)
        conn.execute(_INSERT, tuple(row[name] for name in _COLUMNS))
        return Head(newest.id + 1, str(row["mac"]))

    def _target_ref(self, value: str | None) -> str | None:
        """The caller's digest of a target. One that is not 32 hex, or is a value MCParr holds, is
        refused: stored as nothing, the limits of its target would not be counted."""
        if value is None:
            return None
        try:
            fits = _TARGET_REF.fullmatch(value) is not None
            fits = fits and not (self._holds is not None and self._holds(value))
        except Exception:  # noqa: BLE001 - what cannot be looked at is not stored
            _log.exception("a target reference was not looked at")
            fits = False
        if not fits:
            raise Refused(Code.ENTRY, "not recorded: the target reference cannot be stored")
        return value

    def _check_disk(self) -> None:
        if self._look_at_disk() < MIN_FREE_BYTES:
            raise Refused(Code.DISK, "not sent: the data directory is low on free space")

    def _look_at_disk(self) -> int:
        """The free bytes of the data directory's disk, telling the owner where they are few."""
        try:
            free = self._disk_free(self.data_dir)
        except OSError:
            free = 0
        if free < LOW_FREE_BYTES:
            severity = Severity.ERROR if free < MIN_FREE_BYTES else Severity.WARNING
            self.health.set(
                HEALTH_DISK, severity, _DISK_FULL if severity is Severity.ERROR else _DISK_LOW
            )
        else:
            self.health.clear(HEALTH_DISK)
        return free

    def _clock_refusal(self) -> Refused:
        self.health.set(HEALTH_CLOCK, Severity.ERROR, _CLOCK_HEALTH)
        return Refused(Code.CLOCK, f"not sent: {CLOCK_MESSAGE}")

    def _unwritable(self, error: Exception) -> Refused:
        name, now = type(error).__name__, self.monotonic()
        if now - self._unwritten.get(name, -math.inf) >= 3600.0:
            _log.error("the journal was not written (%s)", name)
            self._unwritten[name] = now
        full = _is_full(error)
        self.health.set(
            HEALTH_JOURNAL, Severity.ERROR, _DISK_WRITE_FAILED if full else _CANNOT_WRITE
        )
        return Refused(Code.UNWRITABLE, FULL_MESSAGE if full else UNWRITABLE_MESSAGE)

    def _tell_unknown(self) -> None:
        with self._reading() as conn:
            found = conn.execute(
                "SELECT COUNT(*) FROM journal WHERE event = 'settled' AND outcome = 'unknown'"
                " AND attempt NOT IN (SELECT attempt FROM journal WHERE event = 'reconciled'"
                " AND (outcome IS NULL OR outcome = 'applied'))"
            ).fetchone()[0]
        if found:
            self.health.set(
                HEALTH_UNKNOWN,
                Severity.WARNING,
                "Some changes were sent and their result is not known. Look at them on the"
                " Journal page.",
            )
        else:
            self.health.clear(HEALTH_UNKNOWN)

    # --- text ----------------------------------------------------------------------------------

    def _stored(self, entry: Entry) -> dict[str, object]:
        """The columns of ``entry`` as they may be stored: free text masked, a value MCParr
        holds withheld, and every other field kept only in its own shape."""
        held = False

        def free(name: str, value: str | None, limit: int | None = None) -> str | None:
            nonlocal held
            if value is None:
                return None
            if self._mask is None or self._holds is None:
                return WITHHELD
            try:
                value = _encodable(value)
                if self._holds(value):
                    held = True
                    return WITHHELD
                masked = _encodable(self._mask(value))
                if self._holds(masked):
                    held = True
                    return WITHHELD
            except Exception:  # noqa: BLE001 - a text that cannot be masked is not stored
                _log.exception("a journal text was not masked")
                return WITHHELD
            return masked[: _LENGTHS[name] if limit is None else limit]

        def planned() -> str | None:
            """The plan and its items, each masked by itself: one that reads like a header or
            a password hides nothing of the next, unless it ends where the value would start."""
            nonlocal held
            room = _LENGTHS["plan"]
            plan = free("plan", entry.plan, sys.maxsize)
            if plan is None or plan == WITHHELD:
                return plan
            items: list[str] = []
            if entry.items:
                if self._holds is None or self._mask is None:
                    return WITHHELD
                try:
                    # A value held, split over items. Each item is looked at once more alone.
                    for joined in ("".join(entry.items), " ".join(entry.items)):
                        if self._holds(_encodable(joined)):
                            held = True
                            return WITHHELD
                    taken = False
                    for item in entry.items:
                        shown = free("plan", item, sys.maxsize)
                        if shown is None or shown == WITHHELD:
                            return WITHHELD
                        items.append(WITHHELD if taken or _SECOND_HALF.match(item) else shown)
                        taken = _opens(_encodable(item), self._mask)
                except Exception:  # noqa: BLE001 - a text that cannot be masked is not stored
                    _log.exception("a journal item was not masked")
                    return WITHHELD
            return _with_items(plan, items, room)

        def across() -> bool:
            """Whether a value the call declared lies across the target and an item, or two
            items. A split that cannot be looked for counts as one."""
            if not entry.items or self._split is None:
                return False
            try:
                return self._split((_encodable(entry.target or ""), *map(_encodable, entry.items)))
            except Exception:  # noqa: BLE001 - a text that cannot be looked at is not stored
                _log.exception("a journal item was not looked at")
                return True

        def shaped(value: str | None, fits: Callable[[str], bool]) -> str | None:
            nonlocal held
            if value is None:
                return None
            value = _encodable(value)
            if not fits(value):
                return WITHHELD
            try:
                if self._holds is not None and self._holds(value):
                    held = True
                    return WITHHELD
            except Exception:  # noqa: BLE001 - a text that cannot be looked at is not stored
                _log.exception("a journal field was not looked at")
                return WITHHELD
            return value

        def word(value: str | None) -> str | None:
            return shaped(value, lambda text: _WORD.fullmatch(text) is not None)

        # What MCParr names itself: no value that a call declared is looked for in it.
        with declaring():
            client = free("client", entry.client)
            tool = free("tool", entry.tool)
            instance = free("instance", entry.instance)
        # What the app said: the entry's own declared values, and no other call's.
        with declaring():
            declare_for_call(entry.declared or ())
            split = across()
            target = WITHHELD if split else free("target", entry.target)
            plan = WITHHELD if split else planned()
            detail = free("detail", entry.detail)
            # The limits count a refusal by the reason its detail starts with. Where what
            # follows it can't be stored as it is, the reason is stored without it.
            reason, sep, _ = (entry.detail or "").partition("; ")
            if sep and reason in ("limit", "gate") and detail != entry.detail:
                detail = free("detail", reason)
        stored: dict[str, object] = {
            "token_id": word(entry.token_id),
            "tier": word(entry.tier),
            "client": client,
            "address": shaped(entry.address, _is_address),
            "tool": tool,
            "instance": instance,
            "class": word(entry.action_class),
            "target": target,
            "target_ref": self._target_ref(entry.target_ref),
            "plan": plan,
            "fingerprint": shaped(
                entry.fingerprint, lambda text: _FINGERPRINT.fullmatch(text) is not None
            ),
            "confirmed_by": word(entry.confirmed_by),
            "latency_ms": None if entry.latency_ms is None else int(entry.latency_ms),
            "status": None if entry.status is None else int(entry.status),
        }
        if held:
            detail = HELD_REMOVED if detail in (None, WITHHELD) else f"{detail}; {HELD_REMOVED}"
        stored["detail"] = detail
        return stored


class _Ended(Enum):
    """What an attempt's end came to in the journal."""

    WRITTEN = "written"
    THERE = "there"  # it was there already
    OTHER = "other"  # it has another end, which stays


class _HeadNotWritten(Refused):
    """The row is stored but the head file is not."""


def _is_address(text: str) -> bool:
    try:
        ipaddress.ip_address(text)
    except ValueError:
        return False
    return True


def _runs(expires: object, now: float) -> bool:
    """Whether a lease that ends at ``expires`` still runs. An end that cannot be read does."""
    return not isinstance(expires, float) or expires > now


def _carried(sent: dict[str, object]) -> dict[str, object]:
    """What a later row of an attempt repeats of its ``sending`` row, so that it can be counted
    by token and tool."""
    names = (
        "attempt",
        "epoch",
        "token_id",
        "tier",
        "tool",
        "instance",
        "class",
        "target",
        "target_ref",
    )
    return {name: sent[name] for name in names}


def _removable(conn: sqlite3.Connection, cutoff: float) -> int | None:
    """The newest id of the longest run of oldest rows that holds only whole attempts, each
    older than ``cutoff`` and finished."""
    attempts: dict[str, tuple[int, float]] = {}
    sent: set[str] = set()
    ended: set[str] = set()
    unknown: set[str] = set()
    reviewed: set[str] = set()
    order: list[tuple[int, str]] = []
    for identifier, attempt, when, event, outcome in conn.execute(
        "SELECT id, attempt, time, event, outcome FROM journal ORDER BY id"
    ):
        order.append((identifier, attempt))
        newest = attempts.get(attempt, (0, when))[1]
        attempts[attempt] = (identifier, max(newest, when))
        if event == "sending":
            sent.add(attempt)
        elif event == "settled":
            ended.add(attempt)
            if outcome == "unknown":
                unknown.add(attempt)
        elif event == "reconciled" and outcome in _REVIEWS:
            reviewed.add(attempt)
    kept = (sent - ended) | (unknown - reviewed)
    through: int | None = None
    needed = 0
    for identifier, attempt in order:
        last, newest = attempts[attempt]
        if attempt in kept or newest >= cutoff:
            break
        needed = max(needed, last)
        if identifier == needed:
            through = identifier
    return through


class Settler:
    """Settles changes, and keeps trying a settle that could not be written: every five seconds
    for ten minutes, from memory. One never written leaves its row ``sending``, which a later
    start ends as ``unknown``.

    ``settle`` returning False means the change was sent and its end is not in the journal: it is
    still being tried, or the attempt has another end there, which stays.

    ``on_give_up(attempt, outcome)`` is called when an outcome is dropped instead of written: after
    the ten minutes, or because the attempt has another end. It runs on the event loop, so it must
    not block; what it raises is logged. What is still pending when the process ends is dropped
    without a call.

    ``on_written(outcome)`` is called the same way when a later try writes an outcome that the
    first could not: the caller of :meth:`settle` was told that it waits."""

    def __init__(
        self,
        journal: Journal,
        *,
        on_give_up: Callable[[str, str], None] | None = None,
        on_written: Callable[[str], None] | None = None,
        monotonic: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = anyio.sleep,
        limiter: anyio.CapacityLimiter | None = None,
    ) -> None:
        self._journal = journal
        # The writes' own threads, so that ends which wait for a lock take none from a send or
        # from a tool that reads.
        self._limiter = limiter
        self.patience = SETTLE_CALL_SECONDS
        self._on_give_up = on_give_up
        self._on_written = on_written
        self._monotonic = monotonic
        self._sleep = sleep
        self._pending: dict[str, tuple[Callable[[], bool], str, float]] = {}

    @property
    def pending(self) -> int:
        return len(self._pending)

    async def settle(
        self,
        attempt: str,
        outcome: str,
        *,
        status: int | None = None,
        latency_ms: int | None = None,
        detail: str | None = None,
        declared: tuple[Literal, ...] = (),
        row_known: bool = True,
    ) -> bool:
        """True only if the outcome is in the journal. False means the change was sent and its
        end is not recorded: it is pending, or the attempt has another end.

        With ``row_known`` off, the caller could not tell whether the change was recorded as
        ``sending``: where it was not, there is nothing to end, and that counts as done."""
        if outcome not in OUTCOMES:
            raise ValueError("not an outcome")

        def write() -> bool:
            try:
                return self._journal.settle(
                    attempt,
                    outcome,
                    status=status,
                    latency_ms=latency_ms,
                    detail=detail,
                    declared=declared,
                )
            except Refused as error:
                if row_known or error.code is not Code.ATTEMPT:
                    raise
                return True

        self._pending[attempt] = (write, outcome, self._monotonic() + SETTLE_GIVE_UP_SECONDS)
        written = False
        with anyio.move_on_after(self.patience, shield=True):
            written = await self._try(attempt, leave=True)
        return written

    async def run(self) -> None:
        while True:
            await self._sleep(SETTLE_EVERY_SECONDS)
            await self.retry()

    async def retry(self) -> None:
        for attempt in list(self._pending):
            found = self._pending.get(attempt)
            if found is None:
                continue
            _write, outcome, until = found
            if self._monotonic() > until:
                del self._pending[attempt]
                _log.error("the end of a change was never recorded in the journal")
                self._give_up(attempt, outcome)
                continue
            if await self._try(attempt) and self._on_written is not None:
                self._on_written(outcome)

    async def _try(self, attempt: str, *, leave: bool = False) -> bool:
        found = self._pending.get(attempt)
        if found is None:
            return True
        write, outcome, _until = found
        try:
            # With ``leave``, a cancel leaves the thread to finish: the attempt stays pending,
            # and writing it twice writes one row.
            recorded = await anyio.to_thread.run_sync(
                write, abandon_on_cancel=leave, limiter=self._limiter
            )
        except Exception:  # noqa: BLE001 - one row that cannot be written must not end the loop
            _log.warning("the end of a change is not recorded yet", exc_info=True)
            return False
        if self._pending.pop(attempt, None) is not None and not recorded:
            _log.error("the end of a change was not recorded: the attempt has another end")
            self._give_up(attempt, outcome)
        return recorded

    def _give_up(self, attempt: str, outcome: str) -> None:
        if self._on_give_up is None:
            return
        try:
            self._on_give_up(attempt, outcome)
        except Exception:  # noqa: BLE001 - a callback must not end the settler
            _log.exception("the dropped end of a change was not told")
