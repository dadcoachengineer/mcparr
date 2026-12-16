"""The shared database, ``mcparr.db`` in the data directory (PRD sections 7 and 8, rule R1).

SQLite in WAL mode with a busy timeout, so the server process and any number of ``--stdio``
processes can write to it at once. It holds:

- ``activity``: one row per tool call (never its result);
- ``app_log``: application-log records, already passed through the R4 redactor;
- ``login_rejections``: rejected logins, keyed by instance and an HMAC of the credential, so no
  process retries a login the service already rejected until the credential changes (R1);
- ``bindings``: the origins the administrator has confirmed for each credential source (section 7).

Every connection is short-lived: open, one transaction, close.
"""

from __future__ import annotations

import contextlib
import os
import sqlite3
import stat
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Final

DB_FILE: Final = "mcparr.db"
BUSY_TIMEOUT_MS: Final = 5000
SCHEMA_VERSION: Final = 1
_DAY: Final = 86400.0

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
    result_bytes INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS activity_time ON activity (time);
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
    instance TEXT PRIMARY KEY,
    credential_hmac TEXT NOT NULL,
    time REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS bindings (
    credential TEXT NOT NULL,
    origin TEXT NOT NULL,
    confirmed_at REAL NOT NULL,
    PRIMARY KEY (credential, origin)
);
"""


class DatabaseError(Exception):
    """The database cannot be opened or has an unknown schema."""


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

    The open never blocks, so a FIFO in its place cannot hang startup.
    """
    flags = os.O_CREAT | os.O_WRONLY | os.O_NONBLOCK | getattr(os, "O_CLOEXEC", 0)
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise DatabaseError(f"{path.name} is not a regular file")
    finally:
        os.close(fd)


class Database:
    """Access to ``mcparr.db``. Safe to use from several processes."""

    def __init__(self, path: Path) -> None:
        self.path = path
        try:
            _create_regular(path)
            conn = sqlite3.connect(path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
            try:
                conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
                (mode,) = conn.execute("PRAGMA journal_mode=WAL").fetchone()
                if str(mode).lower() != "wal":
                    raise DatabaseError(
                        f"the database cannot use WAL mode on this filesystem ({mode}); put the "
                        "data directory on a local filesystem"
                    )
            finally:
                conn.close()
        except (OSError, sqlite3.Error) as error:
            raise DatabaseError(f"database cannot be opened: {type(error).__name__}") from None
        with self._connect() as conn:
            for statement in _SCHEMA.split(";"):
                if statement.strip():
                    conn.execute(statement)
            row = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
            if row is None:
                conn.execute(
                    "INSERT OR IGNORE INTO meta (key, value) VALUES ('schema_version', ?)",
                    (str(SCHEMA_VERSION),),
                )
            elif row[0] != str(SCHEMA_VERSION):
                raise DatabaseError("the database's schema version is not supported")

    @contextmanager
    def _connect(self) -> Iterator[sqlite3.Connection]:
        """One transaction. Every SQLite failure in it (a lock held too long, a corrupt or foreign
        file) is raised as DatabaseError."""
        try:
            conn = sqlite3.connect(self.path, timeout=BUSY_TIMEOUT_MS / 1000, isolation_level=None)
        except sqlite3.Error as error:
            raise DatabaseError(f"database cannot be opened: {type(error).__name__}") from None
        try:
            conn.execute(f"PRAGMA busy_timeout={BUSY_TIMEOUT_MS}")
            conn.execute("BEGIN IMMEDIATE")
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

    # --- activity -------------------------------------------------------------------------------

    def add_activity(self, entry: ActivityEntry) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO activity (time, client, tool, instance, arguments, outcome,"
                " duration_ms, result_bytes) VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    entry.time,
                    entry.client,
                    entry.tool,
                    entry.instance,
                    entry.arguments,
                    entry.outcome,
                    entry.duration_ms,
                    entry.result_bytes,
                ),
            )

    def recent_activity(self, limit: int = 100) -> list[ActivityEntry]:
        with self._connect() as conn:
            rows = conn.execute(
                "SELECT time, client, tool, instance, arguments, outcome, duration_ms, result_bytes"
                " FROM activity ORDER BY id DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [ActivityEntry(*row) for row in rows]

    # --- application log ------------------------------------------------------------------------

    def add_log(self, *, time: float, level: str, logger: str, process: str, message: str) -> None:
        with self._connect() as conn:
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

    # --- login rejections (R1) ------------------------------------------------------------------

    def is_login_rejected(self, instance: str, credential_hmac: str) -> bool:
        """True if this instance's login with this credential was rejected and not yet changed."""
        with self._connect() as conn:
            row = conn.execute(
                "SELECT credential_hmac FROM login_rejections WHERE instance = ?", (instance,)
            ).fetchone()
        return row is not None and row[0] == credential_hmac

    def record_login_rejection(self, instance: str, credential_hmac: str) -> None:
        with self._connect() as conn:
            conn.execute(
                "INSERT INTO login_rejections (instance, credential_hmac, time) VALUES (?, ?, ?)"
                " ON CONFLICT (instance) DO UPDATE SET credential_hmac = excluded.credential_hmac,"
                " time = excluded.time",
                (instance, credential_hmac, time.time()),
            )

    def clear_login_rejection(self, instance: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM login_rejections WHERE instance = ?", (instance,))

    # --- origin bindings (section 7) ------------------------------------------------------------

    def is_bound(self, credential: str, origin: str) -> bool:
        with self._connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM bindings WHERE credential = ? AND origin = ?", (credential, origin)
            ).fetchone()
        return row is not None

    def confirm_binding(self, credential: str, origin: str) -> None:
        """Record a binding. Callers must have checked the administrator's password first."""
        with self._connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO bindings (credential, origin, confirmed_at)"
                " VALUES (?, ?, ?)",
                (credential, origin, time.time()),
            )

    def remove_bindings(self, credential: str) -> None:
        with self._connect() as conn:
            conn.execute("DELETE FROM bindings WHERE credential = ?", (credential,))

    # --- retention ------------------------------------------------------------------------------

    def prune(self, *, activity_days: int, log_days: int, now: float | None = None) -> None:
        current = time.time() if now is None else now
        with self._connect() as conn:
            conn.execute("DELETE FROM activity WHERE time < ?", (current - activity_days * _DAY,))
            conn.execute("DELETE FROM app_log WHERE time < ?", (current - log_days * _DAY,))
