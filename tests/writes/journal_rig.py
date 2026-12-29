"""A journal and a lease on one data directory, with clocks a test moves, and a fake app that
counts the requests that reach it."""

from __future__ import annotations

import contextlib
import sqlite3
from collections.abc import Iterator
from pathlib import Path

from mcparr.db import DB_FILE, Database
from mcparr.health import Health
from mcparr.writes.journal import Check, Entry, Journal, Refused, new_attempt
from mcparr.writes.lease import Lease

SECRET = "fake-api-key-0000"
ENTRY = Entry(
    token_id="t_fake",
    tier="local",
    client="fake-client",
    address="192.0.2.7",
    tool="fake_set",
    instance="main",
    action_class="local",
    target="A Made Up Show (id 1)",
    plan="monitored: no to yes",
    fingerprint="ab" * 32,
    confirmed_by="model-token",
    declared=(),
)


class Clock:
    def __init__(self, start: float) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class Rig:
    """One server's journal and lease. ``requests`` is what reached the app."""

    def __init__(
        self,
        data_dir: Path,
        *,
        name: str = "server-a",
        wall: Clock | None = None,
        mono: Clock | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.wall = wall or Clock(1_800_000_000.0)
        self.mono = mono or Clock(1000.0)
        self.free = 10 * 1024**3
        self.health = Health()
        self.db = Database(data_dir / DB_FILE)
        self.journal = Journal(
            self.db,
            process=name,
            health=self.health,
            mask=lambda text: text.replace("secret-name", "[REDACTED]"),
            holds=lambda text: SECRET in text,
            wall=self.wall,
            disk_free=lambda path: self.free,
        )
        self.lease = Lease(self.db, name, wall=self.wall, monotonic=self.mono)
        self.requests: list[str] = []

    def advance(self, seconds: float) -> None:
        self.wall.now += seconds
        self.mono.now += seconds

    def send(self, entry: Entry = ENTRY, *, check: Check | None = None, settle: str = "") -> str:
        """What a change does: record, check the fence, send once, record the end."""
        attempt = new_attempt()
        epoch = self.journal.append_sending(attempt, entry, self.lease, check=check)
        if self.journal.fence(attempt, self.lease, epoch):
            self.requests.append(attempt)
            if settle:
                self.journal.settle(attempt, settle, status=200, latency_ms=5)
        return attempt

    def refused(self, entry: Entry = ENTRY, *, check: Check | None = None) -> Refused:
        """A send that must be refused: the refusal, after checking nothing was sent."""
        before = len(self.requests)
        try:
            self.send(entry, check=check)
        except Refused as error:
            assert len(self.requests) == before
            return error
        raise AssertionError("not refused")

    def events(self) -> list[str]:
        return [str(row["event"]) for row in self.journal.rows()]


def started(data_dir: Path, **kwargs: object) -> Rig:
    rig = Rig(data_dir, **kwargs)  # type: ignore[arg-type]
    assert rig.lease.acquire()
    return rig


@contextlib.contextmanager
def hand_edit(data_dir: Path) -> Iterator[sqlite3.Connection]:
    """The database as someone with the file edits it: the triggers dropped first."""
    conn = sqlite3.connect(data_dir / DB_FILE)
    try:
        for trigger in ("journal_no_update", "journal_no_delete", "journal_no_replace"):
            conn.execute(f"DROP TRIGGER IF EXISTS {trigger}")
        yield conn
        conn.commit()
    finally:
        conn.close()


def files(data_dir: Path) -> dict[str, tuple[int, bytes]]:
    return {
        path.name: (path.stat().st_mtime_ns, path.read_bytes())
        for path in sorted(data_dir.iterdir())
    }
