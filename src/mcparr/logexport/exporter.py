"""The log exporter (PRD section 8). Only the server process runs it.

- It holds a lease in the shared database while it exports, so a second server on the same data
  directory (an overlapping container replacement) waits instead of sending the same records.
- Each enabled destination is a task of its own. It reads new records from the database in id
  order, so records written by ``--stdio`` processes are exported too, and saves the last id sent
  per stream after each batch, and when a batch is cut short by a failure or a stop, so a restart
  neither loses nor repeats records. (A process killed between a send and that save sends at most
  that one batch again.)
- A destination seen for the first time starts after the newest record, so a new collector is not
  sent the whole retained history.
- A destination that fails reconnects with backoff and catches up. Records that retention removed
  before they were sent are counted as a gap. Failing, lagging and gaps are health messages.
- Tool calls never wait on it: they only write to the database, as before.
"""

from __future__ import annotations

import logging
import os
import socket
import time
import uuid
from collections.abc import Callable, Sequence, Set
from typing import Final

import anyio

from mcparr.config import LogDestination
from mcparr.db import Database, DatabaseError
from mcparr.health import Health, Severity
from mcparr.logexport.format import STREAMS, Entry, activity_entry, app_entry, frame, probe_entry
from mcparr.logexport.format import record as make_record
from mcparr.logexport.transport import EXPORT_ERRORS, Connection, connect

LEASE_SECONDS: Final = 30.0
RENEW_SECONDS: Final = 10.0
POLL_SECONDS: Final = 1.0
BATCH: Final = 100
FIRST_BACKOFF_SECONDS: Final = 1.0
MAX_BACKOFF_SECONDS: Final = 60.0
LAG_SECONDS: Final = 300.0
STABLE_SECONDS: Final = 5.0
LEASE_HEALTH_KEY: Final = "export:lease"
_TABLES: Final = {"app": "app_log", "activity": "activity"}

_log = logging.getLogger("mcparr.logexport")


def health_keys(name: str) -> tuple[str, str, str]:
    """A destination's health keys: failing, behind, and gap."""
    return f"export:{name}", f"export:{name}:behind", f"export:{name}:gap"


def _streams_on(destinations: Sequence[LogDestination]) -> set[tuple[str, str]]:
    return {
        (d.name, stream)
        for d in destinations
        for stream, on in zip(STREAMS, (d.app_log, d.activity), strict=True)
        if on
    }


def default_hostname() -> str:
    return socket.gethostname()


async def send_probe(destination: LogDestination, *, hostname: str, now: float) -> None:
    """Send one test record (the Test button). Raises one of ``EXPORT_ERRORS`` on failure."""
    async with connect(destination) as connection:
        await connection.send(
            frame(make_record(probe_entry(now), destination, hostname), connection.framing)
        )


class Exporter:
    def __init__(
        self,
        db: Database,
        destinations: Callable[[], Sequence[LogDestination]],
        health: Health,
        *,
        hostname: str | None = None,
        clock: Callable[[], float] = time.time,
        poll_seconds: float = POLL_SECONDS,
        renew_seconds: float = RENEW_SECONDS,
        first_backoff_seconds: float = FIRST_BACKOFF_SECONDS,
    ) -> None:
        self._db = db
        self._destinations = destinations
        self._health = health
        self._hostname = hostname or default_hostname()
        self._clock = clock
        self._poll = poll_seconds
        self._renew = renew_seconds
        self._first_backoff = first_backoff_seconds
        self._holder = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex[:8]}"
        self._gaps: dict[str, int] = {}

    async def run(self) -> None:
        running: dict[str, tuple[LogDestination, anyio.CancelScope, anyio.Event]] = {}
        renewed_at: float | None = None
        held = False
        forgotten: frozenset[tuple[str, str]] | None = None
        try:
            async with anyio.create_task_group() as group:
                while True:
                    wanted = [d for d in self._destinations() if d.enabled]
                    now = time.monotonic()
                    if wanted and (renewed_at is None or now - renewed_at >= self._renew):
                        held = await self._take_lease()
                        renewed_at = now
                    if not held:
                        # Another server may change the places while it holds the lease: forget
                        # again on taking it back, even with this server's streams unchanged (#35).
                        forgotten = None
                    target = {d.name: d for d in wanted} if held else {}
                    stopped = []
                    for name, (destination, scope, done) in list(running.items()):
                        if target.get(name) != destination:
                            scope.cancel()
                            stopped.append(done)
                            del running[name]
                            for key in health_keys(name):
                                self._health.clear(key)
                            self._gaps.pop(name, None)
                    # A cancelled task still finishes a database call it is in, such as saving a
                    # place: wait for it, so no place is saved after it is forgotten below.
                    for done in stopped:
                        await done.wait()
                    if not wanted and held:
                        # A lease not released expires by itself; it is not retried.
                        await self._forget(set())
                        await self._release_lease()
                        held = False
                        renewed_at = None
                        forgotten = None
                    self._lease_health(held, bool(wanted))
                    for name, destination in target.items():
                        if name not in running:
                            scope = anyio.CancelScope()
                            done = anyio.Event()
                            running[name] = (destination, scope, done)
                            group.start_soon(self._destination, destination, scope, done)
                    # Places of what is off go once its task is cancelled, whenever that changes.
                    keep = frozenset(_streams_on(wanted))
                    if held and keep != forgotten:
                        forgotten = keep if await self._forget(keep) else None
                    await anyio.sleep(self._poll)
        finally:
            if held:
                with anyio.CancelScope(shield=True):
                    await self._release_lease()

    async def _forget(self, keep: Set[tuple[str, str]]) -> bool:
        """Drop the place of every destination or stream that is off, so switching it on again
        starts after the newest record, as a new one does, rather than replaying history."""
        try:
            await anyio.to_thread.run_sync(self._db.keep_export_cursors, set(keep))
        except DatabaseError:
            _log.warning("the log export places of destinations switched off were not cleared")
            return False
        return True

    async def _release_lease(self) -> bool:
        try:
            await anyio.to_thread.run_sync(self._db.release_export_lease, self._holder)
        except DatabaseError:
            _log.warning("the log export lease was not released; it expires by itself")
            return False
        return True

    async def _take_lease(self) -> bool:
        try:
            return await anyio.to_thread.run_sync(
                lambda: self._db.take_export_lease(
                    self._holder, now=self._clock(), seconds=LEASE_SECONDS
                )
            )
        except DatabaseError:
            _log.exception("the log export lease could not be taken")
            return False

    def _lease_health(self, held: bool, wanted: bool) -> None:
        if wanted and not held:
            self._health.set(
                LEASE_HEALTH_KEY,
                Severity.WARNING,
                "another MCParr server on this data directory is exporting logs; this one waits",
            )
        else:
            self._health.clear(LEASE_HEALTH_KEY)

    async def _destination(
        self, destination: LogDestination, scope: anyio.CancelScope, done: anyio.Event
    ) -> None:
        try:
            with scope:
                await self._export(destination)
        finally:
            done.set()

    async def _export(self, destination: LogDestination) -> None:
        streams = [
            stream
            for stream, on in zip(STREAMS, (destination.app_log, destination.activity), strict=True)
            if on
        ]
        if not streams:
            return
        failing_key = health_keys(destination.name)[0]
        backoff = self._first_backoff
        failing = False
        while True:
            try:
                cursors = await anyio.to_thread.run_sync(self._cursors, destination.name, streams)
                async with connect(destination) as connection:
                    # Working again once the connection outlasts an idle poll, or has stayed up
                    # STABLE_SECONDS while sending: a collector that closes after every batch
                    # stays failing and backs off.
                    idled = False
                    opened = time.monotonic()
                    while True:
                        if await connection.closed_by_peer():
                            raise anyio.EndOfStream
                        sent = await self._batch(destination, connection, streams, cursors)
                        if idled or time.monotonic() - opened >= STABLE_SECONDS:
                            if failing:
                                _log.info("log export to %s works again", destination.name)
                                failing = False
                            self._health.clear(failing_key)
                            backoff = self._first_backoff
                        if not sent:
                            await anyio.sleep(self._poll)
                            idled = True
            except (*EXPORT_ERRORS, DatabaseError) as error:
                self._health.set(
                    failing_key,
                    Severity.ERROR,
                    f"log export to {destination.name} ({destination.host} port "
                    f"{destination.effective_port}) fails: {type(error).__name__}; retrying",
                )
                if not failing:
                    _log.warning(
                        "log export to %s fails: %s; retrying",
                        destination.name,
                        type(error).__name__,
                    )
                    failing = True
                await anyio.sleep(backoff)
                backoff = min(backoff * 2, MAX_BACKOFF_SECONDS)

    def _cursors(self, name: str, streams: Sequence[str]) -> dict[str, int]:
        """Each stream's place: a new one, or one past the newest record (a restored database),
        starts after the newest record."""
        cursors = self._db.export_cursors(name)
        last = self._db.last_ids()
        for stream in streams:
            newest = last[_TABLES[stream]]
            if stream not in cursors or cursors[stream] > newest:
                cursors[stream] = newest
                self._db.save_export_cursor(name, stream, newest)
        return cursors

    def _read(self, stream: str, after: int) -> list[Entry]:
        if stream == "app":
            return [app_entry(r) for r in self._db.logs_after(after, BATCH)]
        return [activity_entry(r) for r in self._db.activity_after(after, BATCH)]

    async def _batch(
        self,
        destination: LogDestination,
        connection: Connection,
        streams: Sequence[str],
        cursors: dict[str, int],
    ) -> bool:
        """Send one batch per stream; True if anything was sent."""
        sent = False
        behind = False
        for stream in streams:
            entries = await anyio.to_thread.run_sync(self._read, stream, cursors[stream])
            if not entries:
                continue
            self._count_gap(destination.name, entries[0].id - cursors[stream] - 1)
            last = cursors[stream]
            try:
                for entry in entries:
                    data = make_record(entry, destination, self._hostname)
                    await connection.send(frame(data, connection.framing))
                    last = entry.id
            finally:
                # Also when the batch is cut short, by a failure or a stop: the place is where
                # the last record sent was, so a restart does not send those again (#449).
                if last != cursors[stream]:
                    cursors[stream] = last
                    with anyio.CancelScope(shield=True):
                        await anyio.to_thread.run_sync(
                            self._db.save_export_cursor, destination.name, stream, last
                        )
            sent = True
            if len(entries) == BATCH and entries[-1].time < self._clock() - LAG_SECONDS:
                behind = True
        behind_key = health_keys(destination.name)[1]
        if behind:
            self._health.set(
                behind_key,
                Severity.WARNING,
                f"log export to {destination.name} is more than {int(LAG_SECONDS // 60)} minutes "
                "behind; it is catching up",
            )
        elif not sent:
            self._health.clear(behind_key)
        return sent

    def _count_gap(self, name: str, missed: int) -> None:
        if missed <= 0:
            return
        total = self._gaps[name] = self._gaps.get(name, 0) + missed
        _log.warning(
            "log export to %s missed %d records that retention removed before they were sent",
            name,
            missed,
        )
        self._health.set(
            health_keys(name)[2],
            Severity.WARNING,
            f"log export to {name} missed {total} records that retention removed before they "
            "were sent",
        )
