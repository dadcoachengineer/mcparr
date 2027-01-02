"""The shared database, ``mcparr.db`` in the data directory (PRD sections 7 and 8, rule R1).

SQLite in WAL mode with a busy timeout, so the server process and any number of ``--stdio``
processes can write to it at once. It holds:

- ``activity``: one row per tool call (never its result), with the transport it came over and,
  over HTTP, the client address after ``server.trusted_proxies`` (#324), and, for a failed call,
  one word of why (#421);
- ``app_log``: application-log records, already passed through the R4 redactor;
- ``login_rejections``: rejected logins, each recorded under the instance that saw it and found by
  an HMAC of the credential alone, so no process retries a login the service already rejected
  until the credential changes or a retry the administrator asked for by its own button logs in,
  whatever the instance is called or wherever it points (R1, #166, #46). Each row's ``seq`` comes
  from a counter in ``meta`` that only grows, so a retry claims, and after its login succeeds
  clears, only rejections stored before it was confirmed;
- ``login_leases``: per credential (by its HMAC), which process is sending a login with it, until
  when, so one login with a credential is in flight at a time across processes (R1, #286);
- ``bindings``: the origins the administrator has confirmed for each credential source (section 7);
- ``admin``: the one administrator of the web interface, with an Argon2id password hash;
- ``sessions``: web interface sessions, keyed by a SHA-256 hash of the session cookie, never the
  cookie itself;
- ``export_lease``: which server process exports logs, until when (section 8);
- ``export_cursor``: per log export destination and stream, the last record sent;
- ``app_snapshot``: a small look at each app (time, answered, version, counts, keyed codes of its
  warnings, root folders' paths and containers' names and ids, with the free bytes of each root
  folder), at most one in six hours for each, kept 30 days, for ``stack_timeline`` (#537, #623);
- ``masking_changes`` and ``masking_snapshot``: the append-only log of changes to what each
  service shows, and the policy last logged (#333);
- ``journal`` and ``journal_anchor``: the append-only, chained record of changes, written before
  a change is sent, and where the chain starts after old rows are removed
  (:mod:`mcparr.writes.journal`); ``writes_lease``: which server process may send changes, until
  when (:mod:`mcparr.writes.lease`); ``writes_snapshot``: the change settings last recorded.

Every connection is short-lived: open, one transaction, close.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import sqlite3
import stat
import time
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import AbstractContextManager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Final

DB_FILE: Final = "mcparr.db"
BUSY_TIMEOUT_MS: Final = 5000
# How long the change to WAL mode is tried while another process holds the new file.
WAL_RETRY_SECONDS: Final = 5.0
_WAL_PAUSE_SECONDS: Final = 0.05
_log = logging.getLogger("mcparr.db")
SCHEMA_VERSION: Final = 2
MAX_LOG_LABEL: Final = 100
# The masking log is kept for good, so a file that flips without end must not fill the disk. At
# the limit the oldest rows go, in the transaction that adds the newest, so the newest change is
# always recorded.
MAX_MASKING_ROWS: Final = 50_000
_DAY: Final = 86400.0
# ``meta`` keys of the highest number given of each kind of numbered marker (#420), then the kind.
_MARKER_HIGH: Final = "marker_high_"
_TOO_HIGH: Final = 999_999_999

_SCHEMA: Final = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS activity (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    client TEXT NOT NULL,
    tool TEXT NOT NULL,
    instance TEXT,
    arguments TEXT NOT NULL,
    outcome TEXT NOT NULL,
    duration_ms INTEGER NOT NULL,
    result_bytes INTEGER NOT NULL,
    transport TEXT,
    address TEXT,
    masking_shown TEXT,
    reason TEXT
);
CREATE INDEX IF NOT EXISTS activity_time ON activity (time);
-- The Activity page's filter lists (#23): each list reads its index, not the table.
-- Made at every open, so a database from an earlier release gains them with no new version.
CREATE INDEX IF NOT EXISTS activity_tool ON activity (tool);
CREATE INDEX IF NOT EXISTS activity_instance ON activity (instance);
CREATE INDEX IF NOT EXISTS activity_outcome ON activity (outcome);
CREATE TABLE IF NOT EXISTS app_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    level TEXT NOT NULL,
    logger TEXT NOT NULL,
    process TEXT NOT NULL,
    message TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS app_log_time ON app_log (time);
CREATE TABLE IF NOT EXISTS login_rejections (
    instance TEXT NOT NULL,
    credential_hmac TEXT NOT NULL,
    time REAL NOT NULL,
    seq INTEGER,
    PRIMARY KEY (instance, credential_hmac)
);
-- Made at every open, so a database from an earlier release gains it with no new version (#286).
CREATE TABLE IF NOT EXISTS login_leases (
    credential_hmac TEXT PRIMARY KEY,
    holder TEXT NOT NULL,
    expires REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bindings (
    credential TEXT NOT NULL,
    origin TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    PRIMARY KEY (credential, origin)
);
CREATE TABLE IF NOT EXISTS admin (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    username TEXT NOT NULL,
    password_hash TEXT NOT NULL,
    created_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS sessions (
    id_hash TEXT PRIMARY KEY,
    csrf TEXT NOT NULL,
    created_at REAL NOT NULL,
    last_seen REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS export_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    holder TEXT NOT NULL,
    expires REAL NOT NULL
);
-- When each bearer token was last used (#464). Made at every open, so a database from an earlier
-- release gains it with no new version, and an older MCParr never reads it.
CREATE TABLE IF NOT EXISTS token_use (
    token_id TEXT PRIMARY KEY,
    last_used REAL NOT NULL
);
-- The name a bearer token was last renamed to (#607), so a token renamed and then revoked with no
-- call in between still stands under its last name in Activity.
CREATE TABLE IF NOT EXISTS token_name (
    token_id TEXT PRIMARY KEY,
    name TEXT NOT NULL,
    time REAL NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS export_cursor (
    destination TEXT NOT NULL,
    stream TEXT NOT NULL,
    last_id INTEGER NOT NULL,
    PRIMARY KEY (destination, stream)
);
CREATE TABLE IF NOT EXISTS tool_memory (
    kind TEXT NOT NULL,
    instance TEXT NOT NULL,
    key TEXT NOT NULL,
    value TEXT NOT NULL,
    PRIMARY KEY (kind, instance, key)
);
CREATE TABLE IF NOT EXISTS app_snapshot (
    kind TEXT NOT NULL,
    instance TEXT NOT NULL,
    taken REAL NOT NULL,
    answered INTEGER NOT NULL,
    version TEXT,
    warnings INTEGER,
    errors INTEGER,
    codes TEXT NOT NULL,
    address TEXT NOT NULL,
    space TEXT NOT NULL DEFAULT '',
    cut INTEGER NOT NULL DEFAULT 0,
    containers TEXT,
    PRIMARY KEY (kind, instance, taken)
);
CREATE TABLE IF NOT EXISTS masking_changes (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    service TEXT NOT NULL,
    kind TEXT NOT NULL,
    from_state TEXT NOT NULL,
    to_state TEXT NOT NULL,
    source TEXT NOT NULL CHECK (source IN ('web', 'file')),
    actor TEXT,
    note TEXT
);
CREATE TABLE IF NOT EXISTS masking_snapshot (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    policy TEXT NOT NULL,
    revision INTEGER NOT NULL
);
-- The tables of changes. Made at every open, so a database from an earlier release gains them
-- with no new version, and an older MCParr never reads them. Nothing puts a row in them until a
-- change is switched on.
CREATE TABLE IF NOT EXISTS journal (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    time REAL NOT NULL,
    attempt TEXT NOT NULL,
    process TEXT,
    epoch INTEGER,
    event TEXT NOT NULL CHECK (event IN
        ('sending', 'settled', 'reconciled', 'asked', 'declined', 'cancelled', 'timed_out',
         'refused', 'config', 'start', 'prune', 'clock', 'head_repaired', 'restore_ack',
         'lease')),
    outcome TEXT,
    token_id TEXT,
    tier TEXT,
    client TEXT,
    address TEXT,
    tool TEXT,
    instance TEXT,
    class TEXT,
    target TEXT,
    target_ref TEXT CHECK (target_ref IS NULL
        OR (length(target_ref) = 32 AND target_ref NOT GLOB '*[^0-9a-f]*')),
    plan TEXT,
    fingerprint TEXT,
    confirmed_by TEXT,
    latency_ms INTEGER,
    status INTEGER,
    detail TEXT,
    prev TEXT NOT NULL,
    mac TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS journal_time ON journal (time);
CREATE INDEX IF NOT EXISTS journal_attempt ON journal (attempt);
CREATE TABLE IF NOT EXISTS journal_anchor (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    through_id INTEGER NOT NULL,
    hash TEXT NOT NULL,
    count INTEGER NOT NULL,
    through_time REAL NOT NULL,
    mac TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS writes_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    holder TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    expires REAL NOT NULL,
    beat REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS writes_apart (
    ref TEXT PRIMARY KEY,
    attempt TEXT NOT NULL,
    sent_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS writes_snapshot (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    policy TEXT NOT NULL,
    revision INTEGER NOT NULL
);
"""
_LEVELS: Final = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")


class _TooManyRows(Exception):
    """Rolls a memory write back: it would keep more rows than allowed."""


def _stored_highs(conn: sqlite3.Connection) -> dict[str, int]:
    rows = conn.execute(
        "SELECT key, value FROM meta WHERE key LIKE ?", (_MARKER_HIGH + "%",)
    ).fetchall()
    found: dict[str, int] = {}
    for key, value in rows:
        kind = key.removeprefix(_MARKER_HIGH)
        # Anything that is not a plain count (a file edited by hand) is read as the largest
        # number, so that no number is given again.
        plain = value.isascii() and value.isdigit() and len(value) <= len(str(_TOO_HIGH))
        found[kind] = int(value) if plain else _TOO_HIGH
    return found


class DatabaseError(Exception):
    """The database cannot be opened or has an unknown schema."""


@dataclass(frozen=True)
class MaskingChange:
    """One change to what a service shows of one kind of value. Never a value, never file text."""

    time: float
    service: str
    kind: str
    from_state: str
    to_state: str
    source: str  # 'web' or 'file'
    actor: str | None  # the administrator for 'web'; None for 'file', which cannot say
    note: str | None  # fixed codes, comma-separated (see masking_audit)
    id: int = 0  # the row's place in the log, for paging; 0 until it is stored


@dataclass(frozen=True)
class MaskingUpdate:
    """What to store: the policy as logged (service to its shown kinds) and the rows."""

    policy: dict[str, list[str]]
    changes: list[MaskingChange]
    # A change made elsewhere that goes with this one (a web save's ``config.yaml``): ``apply`` runs
    # after the rows are inserted and before the commit, and ``undo`` puts it back if the commit
    # then fails. With ``store`` False nothing is inserted and only ``apply`` runs.
    apply: Callable[[], None] | None = None
    undo: Callable[[], None] | None = None
    store: bool = True


@dataclass(frozen=True)
class LoginRetryClaim:
    """A retry's claim on one login (#46): ``seq`` stamps the rejections it may clear once that
    login succeeds; ``rejected`` says whether there were any."""

    seq: int
    rejected: bool


@dataclass(frozen=True)
class ActivityEntry:
    time: float
    client: str
    tool: str
    instance: str | None
    arguments: str
    outcome: str
    duration_ms: int
    result_bytes: int
    # "stdio" or "http"; None in a row recorded before MCParr kept it (#324).
    transport: str | None = None
    # Over HTTP, the client's address after server.trusted_proxies; never returned by an MCP tool
    # or sent by log export.
    address: str | None = None
    # The kinds of value the call's service showed beyond its defaults, as a comma list (#333);
    # None where it showed none, and in a row recorded before MCParr kept it.
    masking_shown: str | None = None
    # Why a failed call failed: one word of mcparr.reasons.REASONS, MCParr's own, never an app's
    # text (#421). None for a call that did not fail, and in a row recorded before MCParr kept it.
    reason: str | None = None
    # Which bearer token an HTTP call came with (#464): its id, which a rename does not change,
    # and its name when the call was made. None over stdio and in a row recorded before MCParr
    # kept it. Never returned by an MCP tool.
    token_id: str | None = None
    token_name: str | None = None


@dataclass(frozen=True)
class ActivityRecord:
    """An :class:`ActivityEntry` as stored, with its id for paging."""

    id: int
    entry: ActivityEntry


@dataclass(frozen=True)
class ActivitySummary:
    calls: int
    failed: int
    # The latest clients with the time each last called, newest first.
    clients: list[tuple[str, float]]
    failures: list[ActivityRecord]


ACTIVITY_FILTERS: Final = ("tool", "instance", "outcome", "reason", "token")
_DISTINCT_ACTIVITY: Final = {
    "tool": "SELECT DISTINCT tool FROM activity ORDER BY tool LIMIT ?",
    "instance": "SELECT DISTINCT instance FROM activity WHERE instance IS NOT NULL"
    " ORDER BY instance LIMIT ?",
    "outcome": "SELECT DISTINCT outcome FROM activity ORDER BY outcome LIMIT ?",
    "reason": "SELECT DISTINCT reason FROM activity WHERE reason IS NOT NULL"
    " ORDER BY reason LIMIT ?",
    # Ids, newest use first: the page labels each with the token's name now, or its last name.
    "token": "SELECT token_id FROM activity WHERE token_id IS NOT NULL"
    " GROUP BY token_id ORDER BY MAX(id) DESC LIMIT ?",
}


@dataclass(frozen=True)
class LogRecord:
    id: int
    time: float
    level: str
    logger: str
    process: str
    message: str


def _create_regular(path: Path) -> None:
    """Create the database file if missing (mode 0600); refuse a path that is not a regular file.

    The open never blocks, so a FIFO in its place cannot hang startup. A dangling symlink at the
    path is followed, so its target is created. Planting a link takes write access to the data
    directory, which already allows replacing ``mcparr.db``.
    """
    flags = os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise DatabaseError(f"{path.name} is not a regular file")
    finally:
        os.close(fd)


def _set_wal(conn: sqlite3.Connection) -> object:
    """Ask for WAL mode, again while another process is at it: two that start on an empty data
    directory at once can get SQLITE_BUSY here, which the busy timeout does not wait out."""
    deadline = time.monotonic() + WAL_RETRY_SECONDS
    while True:
        try:
            (mode,) = conn.execute("PRAGMA journal_mode=WAL").fetchone()
            return mode
        except sqlite3.OperationalError as error:
            busy = str(getattr(error, "sqlite_errorname", "")).startswith("SQLITE_BUSY")
            if not busy or time.monotonic() >= deadline:
                raise
        time.sleep(_WAL_PAUSE_SECONDS)


@dataclass(frozen=True)
class Admin:
    username: str
    password_hash: str = field(repr=False)


@dataclass(frozen=True)
class Session:
    csrf: str = field(repr=False)
    created_at: float
    last_seen: float


@dataclass(frozen=True)
class SnapshotRow:
    """One look at an app, as ``app_snapshot`` keeps it. ``version`` is a plain version or a keyed
    code, ``codes`` one keyed code per warning, ``address`` a keyed code of the instance's address.
    ``answered`` False, or a count None, means the app did not answer, or the list was not read:
    never a zero."""

    kind: str
    instance: str
    taken: float
    answered: bool
    version: str | None
    warnings: int | None
    errors: int | None
    codes: tuple[str, ...]
    address: str
    # One ``code:free_bytes`` for each place the app keeps media: a keyed code of the path, and
    # the free bytes there. Never the path.
    space: tuple[str, ...] = ()
    # True for a look that was not given: the app did not answer in the time a call gave it. It
    # says nothing of the app, is not compared with, and is asked for again after an hour.
    cut: bool = False
    # One ``name.id`` pair of keyed codes for each container of a whole list, never a name or an
    # id. None where no whole list was read, which is not the same as no container.
    containers: tuple[str, ...] | None = None


# How a look is kept (#537): not twice within this long, and not longer than this.
SNAPSHOT_GAP_SECONDS: Final = 6 * 3600.0
SNAPSHOT_KEEP_SECONDS: Final = 30 * _DAY
# A look that was not given (``SnapshotRow.cut``) is asked for again after this long.
SNAPSHOT_RETRY_SECONDS: Final = 3600.0
# A look dated this far after now is from a clock that was wrong: it goes.
SNAPSHOT_SKEW_SECONDS: Final = 120.0


class Database:
    """Access to ``mcparr.db``. Safe to use from several processes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            _create_regular(path)
            conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
            try:
                conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
                mode = _set_wal(conn)
                if str(mode).lower() != "wal":
                    raise DatabaseError(
                        f"the database cannot use WAL mode on this filesystem ({mode}); put the "
                        "data directory on a local filesystem"
                    )
            finally:
                conn.close()
        except (OSError, ValueError) as error:
            # A path with a NUL byte raises ValueError before any file is touched.
            raise DatabaseError(f"database cannot be opened: {type(error).__name__}") from None
        except sqlite3.Error as error:
            name = getattr(error, "sqlite_errorname", "") or type(error).__name__
            raise DatabaseError(f"database cannot be opened: {name}") from None
        with self._connect() as conn:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is not None and row[0] == "1":
                _migrate_from_1(conn)
                row = (str(SCHEMA_VERSION),)
            if row is None:
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif row[0] != str(SCHEMA_VERSION):
                raise DatabaseError("the database's schema version is not supported")
            _add_masking_log_guard(conn)
            _add_journal_guard(conn)
            _add_rejection_seq(conn)
            _add_activity_transport(conn)
            _add_snapshot_cut(conn)
            _add_snapshot_containers(conn)

    @contextmanager
    def _connect(
        self,
        *,
        begin: str = "BEGIN IMMEDIATE",
        synchronous: str | None = None,
        busy: float | None = None,
    ) -> Iterator[sqlite3.Connection]:
        """One transaction. Every SQLite failure in it (a lock held too long, a corrupt or foreign
        file) is raised as DatabaseError."""
        wait = BUSY_TIMEOUT_MS if busy is None else round(busy * 1000)
        try:
            conn = sqlite3.connect(self.path, timeout=wait / 1000, isolation_level=None)
        except sqlite3.Error as error:
            raise DatabaseError(f"database cannot be opened: {type(error).__name__}") from None
        try:
            conn.execute(f"PRAGMA busy_timeout={wait}")
            if synchronous is not None:
                conn.execute(f"PRAGMA synchronous={synchronous}")
            conn.execute(begin)
            try:
                yield conn
            except BaseException:
                with contextlib.suppress(sqlite3.Error):
                    conn.execute("ROLLBACK")
                raise
            conn.execute("COMMIT")
        except sqlite3.Error as error:
            # SQLite's code name (SQLITE_BUSY, SQLITE_CORRUPT) says what went wrong without
            # quoting anything stored.
            code = getattr(error, "sqlite_errorname", "")
            raise DatabaseError(f"database error: {type(error).__name__} {code}".strip()) from None
        finally:
            conn.close()

    def transaction(
        self, *, busy: float | None = None
    ) -> AbstractContextManager[sqlite3.Connection]:
        """One write transaction, for the tables another module keeps (the journal and the
        writer lease). It holds the database's write lock from its first statement, and its
        commit is on the disk before it returns. ``busy`` is how many seconds it waits for another
        writer, in place of :data:`BUSY_TIMEOUT_MS`."""
        return self._connect(synchronous="FULL", busy=busy)

    def reading(self, *, busy: float | None = None) -> AbstractContextManager[sqlite3.Connection]:
        """One read transaction: it sees the database as of its first read, and holds no writer
        up. ``busy`` is as for :meth:`transaction`."""
        return self._connect(begin="BEGIN", busy=busy)

    def check_readable(self, *, busy: float) -> None:
        """Read a row, or raise DatabaseError. It does not make the file, as opening a connection
        otherwise does: a database that is gone is not readable. ``busy`` is how many seconds it
        waits for a lock."""
        uri = f"{self.path.absolute().as_uri()}?mode=rw"
        try:
            with contextlib.closing(sqlite3.connect(uri, uri=True, timeout=busy)) as conn:
                conn.execute("SELECT key FROM meta LIMIT 1").fetchone()
        except sqlite3.Error as error:
            code = getattr(error, "sqlite_errorname", "")
            raise DatabaseError(f"database error: {type(error).__name__} {code}".strip()) from None

    # --- activity -------------------------------------------------------------------------------

    def marker_highs(self) -> dict[str, int]:
        """The highest number of each kind of numbered marker given so far (#420): counts only,
        never a value, a tag or a key. A kind with none, as in a database from before numbers,
        reads 0. Raises DatabaseError where the database cannot be read."""
        with self._connect() as conn:
            return _stored_highs(conn)

    def add_activity(
        self, entry: ActivityEntry, marker_highs: Mapping[str, int] | None = None
    ) -> dict[str, int]:
        """The row of a call. With ``marker_highs``, the highest numbers the process has given, in
        the same transaction: each is kept only if it is above the one stored (#420). Returns the
        counts stored then, which another server on the same folder may have raised; none
        without ``marker_highs``."""
        with self._connect() as conn:
            for kind, high in (marker_highs or {}).items():
                conn.execute(
                    "INSERT INTO meta (key, value) VALUES (?, ?) ON CONFLICT (key) DO UPDATE"
                    " SET value = excluded.value WHERE"
                    " CAST(excluded.value AS INTEGER) > CAST(value AS INTEGER)",
                    (_MARKER_HIGH + kind, str(high)),
                )
            conn.execute(
                "INSERT INTO activity (time, client, tool, instance, arguments, outcome,"
                " duration_ms, result_bytes, transport, address, masking_shown, reason,"
                " token_id, token_name)"
                " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.time,
                    entry.client,
                    entry.tool,
                    entry.instance,
                    entry.arguments,
                    entry.outcome,
                    entry.duration_ms,
                    entry.result_bytes,
                    entry.transport,
                    entry.address,
                    entry.masking_shown,
                    entry.reason,
                    entry.token_id,
                    entry.token_name,
                ),
            )
            return _stored_highs(conn) if marker_highs else {}

    def recent_activity(self, limit: int = 100) -> list[ActivityEntry]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT time, client, tool, instance, arguments, outcome, duration_ms,"
                " result_bytes, transport, address, masking_shown, reason, token_id, token_name"
                " FROM activity"
                " ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [ActivityEntry(*row) for row in rows]

    def activity_page(
        self,
        *,
        before_id: int | None = None,
        filters: Mapping[str, str] | None = None,
        limit: int = 100,
    ) -> list[ActivityRecord]:
        """Newest calls first, older than ``before_id`` if given, matching every filter exactly."""
        given = dict(filters or {})
        unknown = set(given) - set(ACTIVITY_FILTERS)
        if unknown:
            raise ValueError(f"no activity filter named {sorted(unknown)}")
        tool, instance, outcome, reason, token = (given.get(c) for c in ACTIVITY_FILTERS)
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, time, client, tool, instance, arguments, outcome, duration_ms,"
                " result_bytes, transport, address, masking_shown, reason, token_id, token_name"
                " FROM activity"
                " WHERE (:before IS NULL OR id < :before)"
                " AND (:tool IS NULL OR tool = :tool)"
                " AND (:instance IS NULL OR instance = :instance)"
                " AND (:outcome IS NULL OR outcome = :outcome)"
                " AND (:reason IS NULL OR reason = :reason)"
                " AND (:token IS NULL OR token_id = :token)"
                " ORDER BY id DESC LIMIT :limit",
                {
                    "before": before_id,
                    "tool": tool,
                    "instance": instance,
                    "outcome": outcome,
                    "reason": reason,
                    "token": token,
                    "limit": limit,
                },
            ).fetchall()
        return [ActivityRecord(row[0], ActivityEntry(*row[1:])) for row in rows]

    def activity_summary(
        self, since: float, *, clients: int = 5, failures: int = 5
    ) -> ActivitySummary:
        """Home's figures: the calls made since ``since`` and how many failed (any outcome but
        ``ok`` and ``cancelled``), the latest clients seen (any time) and the latest failures."""
        with self._connect() as conn:
            calls, failed = conn.execute(
                "SELECT COUNT(*), COALESCE(SUM(outcome NOT IN ('ok', 'cancelled')), 0)"
                " FROM activity WHERE time >= ?",
                (since,),
            ).fetchone()
            seen = conn.execute(
                "SELECT client, MAX(time) AS last FROM activity GROUP BY client"
                " ORDER BY last DESC LIMIT ?",
                (clients,),
            ).fetchall()
            bad = conn.execute(
                "SELECT id, time, client, tool, instance, arguments, outcome, duration_ms,"
                " result_bytes, transport, address, masking_shown, reason, token_id, token_name"
                " FROM activity"
                " WHERE outcome NOT IN ('ok', 'cancelled') ORDER BY time DESC, id DESC LIMIT ?",
                (failures,),
            ).fetchall()
        return ActivitySummary(
            calls=int(calls),
            failed=int(failed),
            clients=[(str(row[0]), float(row[1])) for row in seen],
            failures=[ActivityRecord(row[0], ActivityEntry(*row[1:])) for row in bad],
        )

    def token_names(self) -> dict[str, str]:
        """The last name each token is known to have had, by token id: what Activity shows for a
        token that is no longer on the list. It is the name at the token's latest recorded call,
        or the name it was renamed to, whichever is newer: a rename whose write failed leaves the
        older one, and a call after it shows the name then."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT a.token_id, a.token_name, a.time FROM activity a WHERE a.id IN"
                " (SELECT MAX(id) FROM activity WHERE token_id IS NOT NULL GROUP BY token_id)"
                " AND a.token_name IS NOT NULL"
            ).fetchall()
            renamed = conn.execute("SELECT token_id, name, time FROM token_name").fetchall()
        names = {str(token_id): (str(name), float(at)) for token_id, name, at in rows}
        for token_id, name, at in renamed:
            if str(token_id) not in names or float(at) > names[str(token_id)][1]:
                names[str(token_id)] = (str(name), float(at))
        return {token_id: name for token_id, (name, _) in names.items()}

    def note_token_names(self, names: Mapping[str, str], when: float) -> None:
        """Keep the name each token was just renamed to, by token id, with the time of the
        rename, so that it's still known when the token has left the list."""
        if not names:
            return
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO token_name (token_id, name, time) VALUES (?, ?, ?)"
                " ON CONFLICT (token_id) DO UPDATE SET name = excluded.name, time = excluded.time"
                " WHERE excluded.time >= token_name.time",
                [(token_id, name, when) for token_id, name in names.items()],
            )

    def token_last_calls(self) -> dict[str, tuple[str, str | None]]:
        """The client and address of each token's latest recorded call, by token id."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT token_id, client, address FROM activity WHERE id IN"
                " (SELECT MAX(id) FROM activity WHERE token_id IS NOT NULL GROUP BY token_id)"
            ).fetchall()
        return {str(token_id): (str(client), address) for token_id, client, address in rows}

    def activity_values(self, limit: int = 500) -> dict[str, list[str]]:
        """The distinct values of each filter column, for the page's filter lists."""
        with self._connect() as conn:
            return {
                column: [row[0] for row in conn.execute(query, (limit,)).fetchall()]
                for column, query in _DISTINCT_ACTIVITY.items()
            }

    # --- application log ------------------------------------------------------------------------

    def add_log(
        self,
        *,
        time: float,
        level: str,
        logger: str,
        process: str,
        message: str,
        busy: float | None = None,
    ) -> None:
        """``busy`` is as for :meth:`transaction`."""
        logger, process = logger[:MAX_LOG_LABEL], process[:MAX_LOG_LABEL]
        with self._connect(busy=busy) as conn:
            conn.execute(
                "INSERT INTO app_log (time, level, logger, process, message)"
                " VALUES (?, ?, ?, ?, ?)",
                (time, level, logger, process, message),
            )

    def logs_after(self, after_id: int = 0, limit: int = 1000) -> list[LogRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, time, level, logger, process, message FROM app_log"
                " WHERE id > ? ORDER BY id LIMIT ?",
                (after_id, limit),
            ).fetchall()
        return [LogRecord(*row) for row in rows]

    def recent_logs(
        self, *, before_id: int | None = None, min_level: str = "DEBUG", limit: int = 100
    ) -> list[LogRecord]:
        """Newest records first, at ``min_level`` or above, older than ``before_id`` if given."""
        if min_level not in _LEVELS:
            raise ValueError(f"unknown log level {min_level!r}")
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, time, level, logger, process, message FROM app_log"
                " WHERE id < ? AND CASE upper(level) WHEN 'DEBUG' THEN 0 WHEN 'INFO' THEN 1"
                " WHEN 'WARNING' THEN 2 WHEN 'ERROR' THEN 3 ELSE 4 END >= ?"
                " ORDER BY id DESC LIMIT ?",
                (
                    before_id if before_id is not None else 2**63 - 1,
                    _LEVELS.index(min_level),
                    limit,
                ),
            ).fetchall()
        return [LogRecord(*row) for row in rows]

    # --- login rejections (R1) ------------------------------------------------------------------

    def is_login_rejected(self, credential_hmac: str) -> bool:
        """True if a login with this credential was ever rejected, whatever the instance that
        recorded it is called now (#166).

        Every rejected credential is kept, not only the latest: a credential tried with Test and
        rejected must not free the saved one rejected before it.
        """
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM login_rejections WHERE credential_hmac = ? LIMIT 1",
                (credential_hmac,),
            ).fetchone()
        return row is not None

    def record_login_rejection(self, instance: str, credential_hmac: str) -> None:
        """Store a rejection with the next ``seq``, also over an older row of the same instance
        and credential, so no retry confirmed before it can clear it (#46)."""
        with self._connect() as conn:
            seq = _next_rejection_seq(conn)
            conn.execute(
                "INSERT INTO login_rejections (instance, credential_hmac, time, seq)"
                " VALUES (?, ?, ?, ?) ON CONFLICT (instance, credential_hmac)"
                " DO UPDATE SET time = excluded.time, seq = excluded.seq",
                (instance, credential_hmac, time.time(), seq),
            )

    def login_rejection_mark(self) -> int:
        """The ``seq`` of the last rejection stored: a retry confirmed now may clear only the
        rejections up to it (#46)."""
        with self._connect() as conn:
            return _login_rejection_seq(conn)

    def claim_login_retry(self, credential_hmac: str, up_to: int) -> LoginRetryClaim | None:
        """Claim the one login of a retry confirmed at the mark ``up_to`` (#46), or None if a
        rejection of this credential, or another retry's claim on it, is newer than the mark.

        The credential's rejections are not cleared: they are stamped with a new ``seq``, so they
        still withhold it from every process, and from any other retry confirmed at ``up_to``,
        until :meth:`clear_login_rejection` runs after the login succeeds. A ban, an error, a
        cancel or a crash leaves them in place. A row stored before ``seq`` was added counts as 0.
        """
        with self._connect() as conn:
            newer = conn.execute(
                "SELECT 1 FROM login_rejections WHERE credential_hmac = ?"
                " AND COALESCE(seq, 0) > ? LIMIT 1",
                (credential_hmac, up_to),
            ).fetchone()
            if newer is not None:
                return None
            seq = _next_rejection_seq(conn)
            cursor = conn.execute(
                "UPDATE login_rejections SET seq = ? WHERE credential_hmac = ?",
                (seq, credential_hmac),
            )
            return LoginRetryClaim(seq, rejected=cursor.rowcount > 0)

    def clear_login_rejection(self, credential_hmac: str, up_to: int) -> bool:
        """Forget this credential's rejections stored up to ``up_to``, under any instance (#46),
        and say whether any was. Only a retry's login that succeeded calls this, with the ``seq``
        it claimed: a rejection stored since is kept. A row stored before ``seq`` was added
        counts as 0."""
        with self._connect() as conn:
            cursor = conn.execute(
                "DELETE FROM login_rejections WHERE credential_hmac = ? AND COALESCE(seq, 0) <= ?",
                (credential_hmac, up_to),
            )
            return cursor.rowcount > 0

    def take_login_lease(
        self, credential_hmac: str, holder: str, *, now: float, seconds: float
    ) -> bool:
        """Take or renew the lease on sending a login with this credential (#286); False while
        another holder's lease on it is unexpired. A holder that never releases it, because its
        process ended, holds it only until it expires."""
        # _connect's transaction is IMMEDIATE, so two processes cannot both read "free" and take it.
        with self._connect() as conn:
            row = conn.execute(
                "SELECT holder, expires FROM login_leases WHERE credential_hmac = ?",
                (credential_hmac,),
            ).fetchone()
            if row is not None and row[0] != holder and row[1] > now:
                return False
            conn.execute(
                "INSERT INTO login_leases (credential_hmac, holder, expires) VALUES (?, ?, ?)"
                " ON CONFLICT (credential_hmac) DO UPDATE SET holder = excluded.holder,"
                " expires = excluded.expires",
                (credential_hmac, holder, now + seconds),
            )
            return True

    def release_login_lease(self, credential_hmac: str, holder: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM login_leases WHERE credential_hmac = ? AND holder = ?",
                (credential_hmac, holder),
            )

    # --- origin bindings (section 7) ------------------------------------------------------------

    def is_bound(self, credential: str, origin: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM bindings WHERE credential = ? AND origin = ?", (credential, origin)
            ).fetchone()
        return row is not None

    def confirm_binding(self, credential: str, origin: str) -> None:
        """Record a binding. Callers must have confirmed the address with the administrator."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO bindings (credential, origin, confirmed_at)"
                " VALUES (?, ?, ?)",
                (credential, origin, time.time()),
            )

    def remove_bindings(self, credential: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM bindings WHERE credential = ?", (credential,))

    # --- the administrator and sessions (section 7) ----------------------------------------------

    def admin(self) -> Admin | None:
        with self._connect() as conn:
            row = conn.execute("SELECT username, password_hash FROM admin WHERE id = 1").fetchone()
        return None if row is None else Admin(row[0], row[1])

    def create_admin(self, username: str, password_hash: str) -> bool:
        """Create the administrator; False, changing nothing, if one already exists."""
        with self._connect() as conn:
            cursor = conn.execute(
                "INSERT OR IGNORE INTO admin (id, username, password_hash, created_at)"
                " VALUES (1, ?, ?, ?)",
                (username, password_hash, time.time()),
            )
            return cursor.rowcount == 1

    def update_admin(self, username: str, password_hash: str) -> bool:
        """Replace the administrator's login and end every session; False if there is none."""
        with self._connect() as conn:
            cursor = conn.execute(
                "UPDATE admin SET username = ?, password_hash = ? WHERE id = 1",
                (username, password_hash),
            )
            conn.execute("DELETE FROM sessions")
            return cursor.rowcount == 1

    def add_session(self, id_hash: str, csrf: str, now: float) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO sessions (id_hash, csrf, created_at, last_seen) VALUES (?, ?, ?, ?)",
                (id_hash, csrf, now, now),
            )

    def session(self, id_hash: str) -> Session | None:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT csrf, created_at, last_seen FROM sessions WHERE id_hash = ?", (id_hash,)
            ).fetchone()
        return None if row is None else Session(*row)

    def touch_session(self, id_hash: str, now: float) -> None:
        with self._connect() as conn:
            conn.execute("UPDATE sessions SET last_seen = ? WHERE id_hash = ?", (now, id_hash))

    def remove_session(self, id_hash: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM sessions WHERE id_hash = ?", (id_hash,))

    def prune_sessions(self, *, now: float, idle_seconds: float, max_age_seconds: float) -> None:
        with self._connect() as conn:
            conn.execute(
                "DELETE FROM sessions WHERE last_seen < ? OR created_at < ?",
                (now - idle_seconds, now - max_age_seconds),
            )

    # --- log export -----------------------------------------------------------------------------

    def activity_after(self, after_id: int, limit: int = 1000) -> list[ActivityRecord]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT id, time, client, tool, instance, arguments, outcome, duration_ms,"
                # The client's transport and address are not exported: NULL stands in for each.
                " result_bytes, NULL, NULL, NULL, reason, NULL, token_name FROM activity"
                " WHERE id > ? ORDER BY id LIMIT ?",
                (after_id, limit),
            ).fetchall()
        return [ActivityRecord(row[0], ActivityEntry(*row[1:])) for row in rows]

    def last_ids(self) -> dict[str, int]:
        """The last id ever given to each stream's records (0 if none): unlike ``MAX(id)``, it
        does not go back when retention removes the newest-but-one records."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT name, seq FROM sqlite_sequence WHERE name IN ('activity', 'app_log')"
            ).fetchall()
        found = {str(name): int(seq) for name, seq in rows}
        return {"activity": found.get("activity", 0), "app_log": found.get("app_log", 0)}

    def take_export_lease(self, holder: str, *, now: float, seconds: float) -> bool:
        """Take or renew the export lease; False while another holder's lease is unexpired."""
        # _connect's transaction is IMMEDIATE, so two servers cannot both read "free" and take it.
        with self._connect() as conn:
            row = conn.execute("SELECT holder, expires FROM export_lease WHERE id = 1").fetchone()
            if row is not None and row[0] != holder and row[1] > now:
                return False
            conn.execute(
                "INSERT INTO export_lease (id, holder, expires) VALUES (1, ?, ?)"
                " ON CONFLICT (id) DO UPDATE SET holder = excluded.holder,"
                " expires = excluded.expires",
                (holder, now + seconds),
            )
            return True

    def touch_token(self, token_id: str, when: float) -> None:
        """Record a use of a bearer token."""
        self.touch_tokens({token_id: when})

    def touch_tokens(self, uses: Mapping[str, float]) -> None:
        """Record the use of several bearer tokens in one write. The newest write wins, also if
        its time is earlier than the stored one: a clock set back would otherwise leave a time in
        the future for good."""
        with self._connect() as conn:
            conn.executemany(
                "INSERT INTO token_use (token_id, last_used) VALUES (?, ?)"
                " ON CONFLICT (token_id) DO UPDATE SET last_used = excluded.last_used",
                list(uses.items()),
            )

    def token_last_used(self, now: float | None = None) -> dict[str, float]:
        """When each token was last used. With ``now``, a time after it (written before the clock
        was set back) is shown as ``now``, never as a time that has not come."""
        with self._connect() as conn:
            rows = conn.execute("SELECT token_id, last_used FROM token_use").fetchall()
        return {
            str(token_id): float(last) if now is None else min(float(last), now)
            for token_id, last in rows
        }

    def prune_token_use(self, keep: Collection[str] | Callable[[], Collection[str] | None]) -> int:
        """Forget the use of tokens that are no longer on the list; returns how many rows went.

        ``keep`` is the ids on the list, or a function that gives them, or None where they are
        not known, and then nothing goes. A function is asked after the rows are read, and only
        those rows are looked at, so a token made and used meanwhile keeps its row."""
        with self._connect(begin="BEGIN") as conn:
            known = [row[0] for row in conn.execute("SELECT token_id FROM token_use")]
            named = [row[0] for row in conn.execute("SELECT token_id FROM token_name")]
        # Outside a transaction: reading the list may take long, and holds no lock here.
        listed = keep() if callable(keep) else keep
        if listed is None:
            return 0
        kept = set(listed)
        with self._connect() as conn:
            gone = [token_id for token_id in known if token_id not in kept]
            for token_id in gone:
                conn.execute("DELETE FROM token_use WHERE token_id = ?", (token_id,))
            # A name is kept for as long as Activity holds a call of the token, and no longer.
            conn.executemany(
                "DELETE FROM token_name WHERE token_id = ? AND token_id NOT IN"
                " (SELECT token_id FROM activity WHERE token_id IS NOT NULL)",
                [(token_id,) for token_id in named if token_id not in kept],
            )
        return len(gone)

    def release_export_lease(self, holder: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM export_lease WHERE id = 1 AND holder = ?", (holder,))

    def export_cursors(self, destination: str) -> dict[str, int]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT stream, last_id FROM export_cursor WHERE destination = ?", (destination,)
            ).fetchall()
        return {str(stream): int(last_id) for stream, last_id in rows}

    def save_export_cursor(self, destination: str, stream: str, last_id: int) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO export_cursor (destination, stream, last_id) VALUES (?, ?, ?)"
                " ON CONFLICT (destination, stream) DO UPDATE SET last_id = excluded.last_id",
                (destination, stream, last_id),
            )

    def keep_export_cursors(self, keep: set[tuple[str, str]]) -> None:
        """Delete every export cursor but the (destination, stream) pairs in ``keep``."""
        with self._connect() as conn:
            rows = conn.execute("SELECT destination, stream FROM export_cursor").fetchall()
            for destination, stream in rows:
                if (destination, stream) not in keep:
                    conn.execute(
                        "DELETE FROM export_cursor WHERE destination = ? AND stream = ?",
                        (destination, stream),
                    )

    # --- tool memory ----------------------------------------------------------------------------
    # What a tool keeps of what it read, per instance, so a later call need not read it again
    # (#118). The table was added without a new schema version: an older MCParr ignores it.

    def memory_read(self, kind: str, instance: str, prefix: str) -> dict[str, str]:
        """The values ``instance`` of ``kind`` keeps under keys starting with ``prefix``."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT key, value FROM tool_memory WHERE kind = ? AND instance = ?"
                " AND substr(key, 1, ?) = ?",
                (kind, instance, len(prefix), prefix),
            ).fetchall()
        return {str(key): str(value) for key, value in rows}

    def memory_write(
        self, kind: str, instance: str, items: Mapping[str, str], *, max_rows: int
    ) -> bool:
        """Keep ``items`` for ``instance`` of ``kind``, replacing a value under the same key, unless
        it would then hold more than ``max_rows``: then nothing is written and False returned."""
        try:
            with self._connect() as conn:
                conn.executemany(
                    "INSERT OR REPLACE INTO tool_memory (kind, instance, key, value)"
                    " VALUES (?, ?, ?, ?)",
                    [(kind, instance, key, value) for key, value in items.items()],
                )
                (count,) = conn.execute(
                    "SELECT COUNT(*) FROM tool_memory WHERE kind = ? AND instance = ?",
                    (kind, instance),
                ).fetchone()
                if int(count) > max_rows:
                    raise _TooManyRows
        except _TooManyRows:
            return False
        return True

    def memory_forget(self, kind: str, instance: str, keys: Sequence[str]) -> None:
        """Delete what ``instance`` of ``kind`` keeps under ``keys``."""
        with self._connect() as conn:
            conn.executemany(
                "DELETE FROM tool_memory WHERE kind = ? AND instance = ? AND key = ?",
                [(kind, instance, key) for key in keys],
            )

    def keep_memory(self, keep: set[tuple[str, str]]) -> None:
        """Delete what every instance keeps but the (kind, instance) pairs in ``keep``: one that
        was removed, or renamed, starts again."""
        with self._connect() as conn:
            rows = conn.execute("SELECT DISTINCT kind, instance FROM tool_memory").fetchall()
            for kind, instance in rows:
                if (kind, instance) not in keep:
                    conn.execute(
                        "DELETE FROM tool_memory WHERE kind = ? AND instance = ?",
                        (kind, instance),
                    )

    # --- snapshots of the apps (#537) -----------------------------------------------------------

    def snapshot_epoch(self) -> int:
        """The number that every deletion of all the looks raises. A store that took it before a
        deletion cannot write after it (``snapshot_take``)."""
        with self._connect() as conn:
            return _epoch_of(conn)

    def snapshot_take(
        self, rows: Sequence[SnapshotRow], *, now: float, epoch: int | None = None
    ) -> int:
        """Keep each of ``rows`` unless its instance was looked at within the last six hours, in
        one transaction, so two calls at once keep one. A look of an instance at another address
        replaces the older looks: they were of another server. Looks past 30 days go. Returns how
        many were kept. With ``epoch``, nothing is kept if all the looks were deleted since that
        number was read, decided in the same transaction as the write."""
        kept = 0
        with self._connect() as conn:
            if epoch is not None and _epoch_of(conn) != epoch:
                return 0
            conn.execute("DELETE FROM app_snapshot WHERE taken < ?", (now - SNAPSHOT_KEEP_SECONDS,))
            # Looks dated after now are from a wrong clock: they go and hold nothing up.
            conn.execute("DELETE FROM app_snapshot WHERE taken > ?", (now + SNAPSHOT_SKEW_SECONDS,))
            for row in rows:
                conn.execute(
                    "DELETE FROM app_snapshot WHERE kind = ? AND instance = ? AND address != ?",
                    (row.kind, row.instance, row.address),
                )
                (last,) = conn.execute(
                    "SELECT MAX(taken) FROM app_snapshot WHERE kind = ? AND instance = ?"
                    " AND cut = 0",
                    (row.kind, row.instance),
                ).fetchone()
                if row.cut:
                    (tried,) = conn.execute(
                        "SELECT MAX(taken) FROM app_snapshot WHERE kind = ? AND instance = ?"
                        " AND cut = 1",
                        (row.kind, row.instance),
                    ).fetchone()
                    # Not given: noted once an hour, and only where a look is due at all.
                    if (last is not None and not row.taken - last >= SNAPSHOT_GAP_SECONDS) or (
                        tried is not None and not row.taken - tried >= SNAPSHOT_RETRY_SECONDS
                    ):
                        continue
                elif last is not None and not row.taken - last >= SNAPSHOT_GAP_SECONDS:
                    continue
                # A look that was not given is replaced by the next one, given or not.
                conn.execute(
                    "DELETE FROM app_snapshot WHERE kind = ? AND instance = ? AND cut = 1",
                    (row.kind, row.instance),
                )
                conn.execute(
                    "INSERT INTO app_snapshot (kind, instance, taken, answered, version, warnings,"
                    " errors, codes, address, space, cut, containers)"
                    " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (
                        row.kind,
                        row.instance,
                        row.taken,
                        int(row.answered),
                        row.version,
                        row.warnings,
                        row.errors,
                        " ".join(row.codes),
                        row.address,
                        " ".join(row.space),
                        int(row.cut),
                        None if row.containers is None else " ".join(row.containers),
                    ),
                )
                kept += 1
        return kept

    def snapshot_looks(
        self, instances: Collection[tuple[str, str]], at: float
    ) -> dict[tuple[str, str], tuple[SnapshotRow | None, SnapshotRow | None]]:
        """For each (kind, instance): the nearest look at or before ``at``, and the latest look."""
        found: dict[tuple[str, str], tuple[SnapshotRow | None, SnapshotRow | None]] = {}
        with self._connect() as conn:
            for kind, instance in instances:
                earlier = conn.execute(
                    "SELECT kind, instance, taken, answered, version, warnings, errors,"
                    " codes, address, space, containers FROM app_snapshot"
                    " WHERE kind = ? AND instance = ?"
                    " AND cut = 0 AND taken <= ? ORDER BY taken DESC LIMIT 1",
                    (kind, instance, at),
                ).fetchone()
                latest = conn.execute(
                    "SELECT kind, instance, taken, answered, version, warnings, errors,"
                    " codes, address, space, containers FROM app_snapshot"
                    " WHERE kind = ? AND instance = ?"
                    " AND cut = 0 ORDER BY taken DESC LIMIT 1",
                    (kind, instance),
                ).fetchone()
                found[(kind, instance)] = (_snapshot_of(earlier), _snapshot_of(latest))
        return found

    def snapshot_unanswered(self, instances: Collection[tuple[str, str]]) -> set[tuple[str, str]]:
        """The (kind, instance) pairs marked as not having given a look in the time a call had,
        kept until one is given. The mark is made only where a look was due (the last one at
        least :data:`SNAPSHOT_GAP_SECONDS` old, or none): an app that failed to answer while
        its look was younger has none."""
        with self._connect() as conn:
            marked = conn.execute("SELECT DISTINCT kind, instance FROM app_snapshot WHERE cut = 1")
            return {(kind, instance) for kind, instance in marked} & set(instances)

    def snapshot_due(
        self, instances: Collection[tuple[str, str]], now: float
    ) -> set[tuple[str, str]]:
        """The (kind, instance) pairs with no look in the last six hours."""
        due: set[tuple[str, str]] = set()
        with self._connect() as conn:
            for kind, instance in instances:
                (last,) = conn.execute(
                    "SELECT MAX(taken) FROM app_snapshot WHERE kind = ? AND instance = ?"
                    " AND cut = 0",
                    (kind, instance),
                ).fetchone()
                (tried,) = conn.execute(
                    "SELECT MAX(taken) FROM app_snapshot WHERE kind = ? AND instance = ?"
                    " AND cut = 1",
                    (kind, instance),
                ).fetchone()
                # A look dated after now is from a wrong clock: it holds nothing up.
                stale = (
                    last is None
                    or now - last >= SNAPSHOT_GAP_SECONDS
                    or last > now + SNAPSHOT_SKEW_SECONDS
                )
                waiting = tried is not None and 0 <= now - tried < SNAPSHOT_RETRY_SECONDS
                if stale and not waiting:
                    due.add((kind, instance))
        return due

    def snapshot_clear(self) -> None:
        """Delete every look, for good: the epoch is raised in the same transaction (a call under
        way cannot write one after it), the freed space is overwritten, and the write-ahead log is
        truncated, so the codes are not left in the bytes of the files. Where the log cannot be
        truncated now (another reader holds it), the hourly prune does it."""
        with self._connect() as conn:
            self._erase_looks(conn)
        self._truncate_log()

    def _erase_looks(self, conn: sqlite3.Connection) -> None:
        conn.execute("PRAGMA secure_delete=ON")
        conn.execute("DELETE FROM app_snapshot")
        conn.execute(
            "INSERT INTO meta (key, value) VALUES ('snapshot_epoch', '1')"
            " ON CONFLICT(key) DO UPDATE SET value = CAST(value AS INTEGER) + 1"
        )

    def _truncate_log(self) -> None:
        """Checkpoint the log and cut it to nothing; a refusal is not an error."""
        try:
            conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        except sqlite3.Error:
            return
        try:
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
        except sqlite3.Error:
            _log.warning("the write-ahead log was not truncated; the next prune will try")
        finally:
            conn.close()

    def snapshot_keep(self, keep: set[tuple[str, str]], *, now: float, enabled: bool) -> None:
        """Delete every look when ``enabled`` is False, else those past 30 days and those of an
        instance that is not in ``keep``: one that was removed, or renamed, starts again."""
        if not enabled:
            with self._connect() as conn:
                (left,) = conn.execute("SELECT COUNT(*) FROM app_snapshot").fetchone()
                if left:
                    self._erase_looks(conn)
            # Also when nothing is left: an earlier truncation may have been refused.
            self._truncate_log()
            return
        with self._connect() as conn:
            conn.execute("DELETE FROM app_snapshot WHERE taken < ?", (now - SNAPSHOT_KEEP_SECONDS,))
            rows = conn.execute("SELECT DISTINCT kind, instance FROM app_snapshot").fetchall()
            for kind, instance in rows:
                if (kind, instance) not in keep:
                    conn.execute(
                        "DELETE FROM app_snapshot WHERE kind = ? AND instance = ?",
                        (kind, instance),
                    )

    # --- masking log ----------------------------------------------------------------------------

    def update_masking(
        self,
        decide: Callable[[dict[str, list[str]] | None], MaskingUpdate | None],
    ) -> list[MaskingChange] | None:
        """Log a change to the masking policy, in one write transaction.

        ``decide`` gets the policy last logged (None if none was) while the write lock is held, so
        two processes cannot both log one change, and returns what to store, or None to store
        nothing. Returns the rows stored. At :data:`MAX_MASKING_ROWS` the oldest rows are deleted,
        in the same transaction, so a change is always recorded.
        """
        applied: MaskingUpdate | None = None
        try:
            with self._connect() as conn:
                row = conn.execute("SELECT policy, revision FROM masking_snapshot").fetchone()
                logged = _read_snapshot(row[0]) if row is not None else None
                update = decide(logged)
                if update is None:
                    return None
                stored: list[MaskingChange] = []
                if update.store:
                    stored = update.changes[-MAX_MASKING_ROWS:]
                    for change in stored:
                        conn.execute(
                            "INSERT INTO masking_changes"
                            " (time, service, kind, from_state, to_state, source, actor, note)"
                            " VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                            (
                                change.time,
                                change.service,
                                change.kind,
                                change.from_state,
                                change.to_state,
                                change.source,
                                change.actor,
                                change.note,
                            ),
                        )
                    conn.execute(
                        "INSERT INTO masking_snapshot (id, policy, revision) VALUES (1, ?, 1)"
                        " ON CONFLICT (id) DO UPDATE SET policy = excluded.policy,"
                        " revision = masking_snapshot.revision + 1",
                        (json.dumps(update.policy, sort_keys=True),),
                    )
                    excess = conn.execute("SELECT COUNT(*) FROM masking_changes").fetchone()[0]
                    if excess > MAX_MASKING_ROWS:
                        _trim_masking_log(conn, excess - MAX_MASKING_ROWS)
                if update.apply is not None:
                    update.apply()
                    applied = update
                return stored if update.store else None
        except BaseException:
            # The rows were rolled back, or the commit failed: the change made with them goes too.
            if applied is not None and applied.undo is not None:
                applied.undo()
            raise

    def masking_changes(self, limit: int = 200, before: int | None = None) -> list[MaskingChange]:
        """The newest changes first; with ``before``, those stored before the row with that id."""
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT time, service, kind, from_state, to_state, source, actor, note, id"
                " FROM masking_changes WHERE id < ? ORDER BY id DESC LIMIT ?",
                (before if before is not None else 2**63 - 1, limit),
            ).fetchall()
        return [MaskingChange(*row) for row in rows]

    def masking_change_count(self) -> int:
        with self._connect() as conn:
            count = conn.execute("SELECT COUNT(*) FROM masking_changes").fetchone()[0]
        return int(count)

    # --- the settings of changes ----------------------------------------------------------------

    def writes_snapshot(self, *, busy: float | None = None) -> str | None:
        """The change settings last recorded in the journal, as stored, or None."""
        with self.reading(busy=busy) as conn:
            row = conn.execute("SELECT policy FROM writes_snapshot WHERE id = 1").fetchone()
        return None if row is None else str(row[0])

    # --- retention ------------------------------------------------------------------------------

    def prune(self, *, activity_days: int, log_days: int, now: float | None = None) -> None:
        current = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute("DELETE FROM activity WHERE time < ?", (current - activity_days * _DAY,))
            conn.execute("DELETE FROM app_log WHERE time < ?", (current - log_days * _DAY,))


def _epoch_of(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = 'snapshot_epoch'").fetchone()
    return int(row[0]) if row is not None else 0


def _snapshot_of(row: Sequence[object] | None) -> SnapshotRow | None:
    if row is None:
        return None
    (
        kind,
        instance,
        taken,
        answered,
        version,
        warnings,
        errors,
        codes,
        address,
        space,
        containers,
    ) = row[:11]
    return SnapshotRow(
        kind=str(kind),
        instance=str(instance),
        taken=float(taken),  # type: ignore[arg-type]
        answered=bool(answered),
        version=None if version is None else str(version),
        warnings=None if warnings is None else int(warnings),  # type: ignore[call-overload]
        errors=None if errors is None else int(errors),  # type: ignore[call-overload]
        codes=tuple(str(codes).split()),
        address=str(address),
        space=tuple(str(space).split()),
        containers=None if containers is None else tuple(str(containers).split()),
    )


_REJECTION_SEQ_KEY: Final = "login_rejection_seq"


def _read_snapshot(text: str) -> dict[str, list[str]] | None:
    """The logged policy, or None if it cannot be read (the log then starts again from defaults)."""
    try:
        data = json.loads(text)
    except ValueError:
        return None
    if not isinstance(data, dict) or not all(
        isinstance(k, str) and isinstance(v, list) and all(isinstance(i, str) for i in v)
        for k, v in data.items()
    ):
        return None
    return data


# Set in ``meta``, inside the one transaction that trims the log, to the newest id the delete
# trigger lets go. A transaction that does not commit leaves no trace of it, so after a crash
# the table refuses DELETE as before.
_TRIM_KEY: Final = "masking_trim_to"
_NO_DELETE_SQL: Final = (
    "CREATE TRIGGER masking_changes_no_delete BEFORE DELETE ON masking_changes"
    " WHEN OLD.id > COALESCE((SELECT CAST(value AS INTEGER) FROM meta"
    " WHERE key = 'masking_trim_to'), 0)"
    " BEGIN SELECT RAISE(ABORT, 'masking_changes is append-only'); END"
)


def _add_masking_log_guard(conn: sqlite3.Connection) -> None:
    """Make ``masking_changes`` refuse UPDATE and DELETE, but for the trim of the oldest rows
    (:func:`_trim_masking_log`). That guards against a bug, not against someone who can write the
    database file. Safe to run again; replaces the first release's trigger, which refused every
    DELETE."""
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS masking_changes_no_update"
        " BEFORE UPDATE ON masking_changes"
        " BEGIN SELECT RAISE(ABORT, 'masking_changes is append-only'); END"
    )
    row = conn.execute(
        "SELECT sql FROM sqlite_master WHERE type = 'trigger'"
        " AND name = 'masking_changes_no_delete'"
    ).fetchone()
    if row is None or _TRIM_KEY not in row[0]:
        conn.execute("DROP TRIGGER IF EXISTS masking_changes_no_delete")
        conn.execute(_NO_DELETE_SQL)


# Set in ``meta`` inside the one transaction that removes old journal rows, to the newest id the
# delete trigger lets go.
JOURNAL_PRUNE_KEY: Final = "journal_prune_to"


def _add_journal_guard(conn: sqlite3.Connection) -> None:
    """Make ``journal`` refuse UPDATE, REPLACE and DELETE, but for the removal of the oldest rows.
    That guards against a bug, not against someone who can write the database file: the chain of
    :mod:`mcparr.writes.journal` shows what such a change did."""
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS journal_no_update BEFORE UPDATE ON journal"
        " BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS journal_no_replace BEFORE INSERT ON journal"
        " WHEN EXISTS (SELECT 1 FROM journal WHERE id = NEW.id)"
        " BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END"
    )
    conn.execute(
        "CREATE TRIGGER IF NOT EXISTS journal_no_delete BEFORE DELETE ON journal"
        " WHEN OLD.id > COALESCE((SELECT CAST(value AS INTEGER) FROM meta"
        " WHERE key = 'journal_prune_to'), 0)"
        " BEGIN SELECT RAISE(ABORT, 'journal is append-only'); END"
    )


def _trim_masking_log(conn: sqlite3.Connection, count: int) -> None:
    """Delete the oldest ``count`` rows. Runs in the caller's write transaction."""
    last = conn.execute(
        "SELECT id FROM masking_changes ORDER BY id LIMIT 1 OFFSET ?", (count - 1,)
    ).fetchone()[0]
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (_TRIM_KEY, str(last)),
    )
    conn.execute("DELETE FROM masking_changes WHERE id <= ?", (last,))
    _end_trim(conn)


def _end_trim(conn: sqlite3.Connection) -> None:
    conn.execute("DELETE FROM meta WHERE key = ?", (_TRIM_KEY,))


def _login_rejection_seq(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (_REJECTION_SEQ_KEY,)).fetchone()
    if row is None:
        return 0
    try:
        return int(row[0])
    except ValueError:
        raise DatabaseError("the login rejection counter is not a number") from None


def _next_rejection_seq(conn: sqlite3.Connection) -> int:
    """Bump the counter, in the caller's transaction, and return its new value."""
    seq = _login_rejection_seq(conn) + 1
    conn.execute(
        "INSERT INTO meta (key, value) VALUES (?, ?)"
        " ON CONFLICT (key) DO UPDATE SET value = excluded.value",
        (_REJECTION_SEQ_KEY, str(seq)),
    )
    return seq


def _add_snapshot_cut(conn: sqlite3.Connection) -> None:
    """Add ``app_snapshot.cut`` to a database made before it (#537)."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(app_snapshot)")}
    if "cut" not in columns:
        conn.execute("ALTER TABLE app_snapshot ADD COLUMN cut INTEGER NOT NULL DEFAULT 0")


def _add_snapshot_containers(conn: sqlite3.Connection) -> None:
    """Add ``app_snapshot.containers`` to a database made before it (#623). The schema version stays
    2: an older MCParr names its columns, never reads this one, and deletes whole rows."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(app_snapshot)")}
    if "containers" not in columns:
        conn.execute("ALTER TABLE app_snapshot ADD COLUMN containers TEXT")


def _add_rejection_seq(conn: sqlite3.Connection) -> None:
    """Add ``login_rejections.seq`` to a database made before it (#46). The schema version stays
    2: an older MCParr names its columns and never reads this one."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(login_rejections)")}
    if "seq" not in columns:
        conn.execute("ALTER TABLE login_rejections ADD COLUMN seq INTEGER")


def _add_activity_transport(conn: sqlite3.Connection) -> None:
    """Add ``activity.transport``, ``activity.address``, ``activity.masking_shown`` and
    ``activity.reason``, ``activity.token_id`` and ``activity.token_name`` to a database made before
    them (#324, #333, #421, #464):
    older rows read as NULL, unknown. The schema version stays 2: an older MCParr names its
    columns, so it never reads these and its rows leave them NULL. The reason's index is made here,
    after the column, since a database from before it has none to index at open."""
    columns = {row[1] for row in conn.execute("PRAGMA table_info(activity)")}
    for column in ("transport", "address", "masking_shown", "reason", "token_id", "token_name"):
        if column not in columns:
            conn.execute(f"ALTER TABLE activity ADD COLUMN {column} TEXT")
    conn.execute("CREATE INDEX IF NOT EXISTS activity_reason ON activity (reason)")
    conn.execute("CREATE INDEX IF NOT EXISTS activity_token ON activity (token_id)")


def _migrate_from_1(conn: sqlite3.Connection) -> None:
    """Schema 1 kept one rejected credential per instance; 2 keeps each (R1). Rows are kept."""
    conn.execute("ALTER TABLE login_rejections RENAME TO login_rejections_1")
    conn.execute(
        "CREATE TABLE login_rejections (instance TEXT NOT NULL, credential_hmac TEXT NOT NULL,"
        " time REAL NOT NULL, PRIMARY KEY (instance, credential_hmac))"
    )
    conn.execute(
        "INSERT INTO login_rejections (instance, credential_hmac, time)"
        " SELECT instance, credential_hmac, time FROM login_rejections_1"
    )
    conn.execute("DROP TABLE login_rejections_1")
    conn.execute("UPDATE meta SET value = ? WHERE key = 'schema_version'", (str(SCHEMA_VERSION),))
