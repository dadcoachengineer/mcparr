"""The writer lease: of the servers on one data directory, one at a time may send changes.

Two servers on one data directory is a normal moment, when a container is replaced. The lease is
one row of ``writes_lease``: who holds it, until when (wall time) and an epoch that grows at each
takeover. Its holder also watches the monotonic clock: with no renewal for ``stale_after``
seconds it counts itself out, whatever the wall clock says. The journal checks the row inside the
transaction that records a change (:meth:`Lease.held_in`), and the holder checks it again right
before the request leaves (:meth:`Lease.still_held`).

A process that only serves ``--stdio`` never takes it. No row is made until :meth:`Lease.acquire`.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from collections.abc import Callable
from typing import Final

import anyio
import anyio.to_thread

from mcparr.db import Database, DatabaseError
from mcparr.writes.where import where

_log = logging.getLogger("mcparr.writes.lease")

TTL_SECONDS: Final = 30.0
RENEW_SECONDS: Final = 10.0
STALE_SECONDS: Final = 20.0
# Another process takes over only this long after the lease expired.
MARGIN_SECONDS: Final = 10.0
# How long a renewal and a release wait for a database another writer holds. A stop waits for
# both and has little time (mcparr.stop). A lease that is not given up ends by itself.
#
# A renewal that fails is tried again while the last one that worked is still fresh: after
# RETRY_SECONDS, or after half of the time left where that is less, so that a try begins shortly
# before the lease goes stale however long each wait for the database really takes (a wait of
# 2 s takes a little more). So a hold of the database is survived, under the same epoch, if it
# ends about 0.2 s or more before STALE_SECONDS after the last renewal that worked: about 9.8 s
# of hold across the next one. A longer one lapses the lease, asked for again every
# RENEW_SECONDS.
RENEW_BUSY_SECONDS: Final = 2.0
RELEASE_BUSY_SECONDS: Final = 0.5
RETRY_SECONDS: Final = 1.0
# The wall clock may be this far before the last renewal.
_SLACK_SECONDS: Final = 5.0


class Lease:
    """This process's side of the writer lease. ``holder`` is the process's name in the journal."""

    def __init__(
        self,
        db: Database,
        holder: str,
        *,
        ttl: float = TTL_SECONDS,
        renew_every: float = RENEW_SECONDS,
        retry_every: float = RETRY_SECONDS,
        stale_after: float = STALE_SECONDS,
        margin: float = MARGIN_SECONDS,
        wall: Callable[[], float] = time.time,
        monotonic: Callable[[], float] = time.monotonic,
        took_over: Callable[[int], None] | None = None,
    ) -> None:
        if not 0 < stale_after < ttl or margin < 0:
            raise ValueError("a lease counts itself out before it expires")
        self.db = db
        self.holder = holder
        self.ttl = ttl
        self.renew_every = renew_every
        self.retry_every = retry_every
        # Whether the last turn's renewal could not be made: the database, not another holder.
        self.renewal_failed = False
        # Whether that was logged since the last renewal that worked.
        self._failure_logged = False
        # The epoch of a takeover that took_over has not yet taken, and the wall time of the
        # last takeover.
        self._untold: int | None = None
        self.taken_at: float | None = None
        self.stale_after = stale_after
        self.margin = margin
        self._wall = wall
        self._monotonic = monotonic
        self._took_over = took_over
        # One renewal or release at a time. Reading what is held takes no lock: the journal reads
        # it inside its own transaction, which a renewal waiting here would be waiting for.
        self._lock = threading.Lock()
        # The epoch held and when it was last renewed, replaced as a whole.
        self._mine: tuple[int, float] | None = None

    @property
    def held(self) -> bool:
        """Whether this process counts itself the holder: a renewal that is not stale. The
        database has the last word, at :meth:`held_in`."""
        return self._fresh() is not None

    def acquire(self) -> bool:
        """Take or renew the lease, in one transaction. False while another holds it. A renewal
        after a lapse gets a new epoch, so nothing recorded before the lapse is sent after it.

        ``took_over`` is called after a takeover. One that raises is logged, and called again
        after each later renewal until it returns; a process that stops before then has not
        recorded the takeover."""
        self.renewal_failed = False
        with self._lock:
            # Before the transaction, so a slow one counts against the renewal.
            started = self._monotonic()
            taken_over = False
            try:
                with self.db.transaction(busy=RENEW_BUSY_SECONDS) as conn:
                    now = self._wall()
                    row = conn.execute(
                        "SELECT holder, epoch, expires FROM writes_lease WHERE id = 1"
                    ).fetchone()
                    if row is None:
                        epoch = 1
                    else:
                        holder, last, expires = str(row[0]), int(row[1]), float(row[2])
                        if holder == self.holder:
                            kept = self._fresh() == last and expires > now
                            epoch = last if kept else last + 1
                        elif now >= expires + self.margin:
                            epoch, taken_over = last + 1, True
                        else:
                            self._mine = None
                            return False
                    conn.execute(
                        "INSERT INTO writes_lease (id, holder, epoch, expires, beat)"
                        " VALUES (1, ?, ?, ?, ?) ON CONFLICT (id) DO UPDATE SET"
                        " holder = excluded.holder, epoch = excluded.epoch,"
                        " expires = excluded.expires, beat = excluded.beat",
                        (self.holder, epoch, now + self.ttl, now),
                    )
            except (DatabaseError, ValueError, TypeError) as error:
                # Not renewed: the last renewal ages until it is stale.
                self.renewal_failed = True
                if not self._failure_logged:
                    self._failure_logged = True
                    _log.warning("the write lease was not renewed (%s)", type(error).__name__)
                return False
            self._mine = (epoch, started)
            self._failure_logged = False
        if taken_over:
            self._untold = epoch
            self.taken_at = self._wall()
        self._tell_takeover(first=taken_over)
        return True

    def _tell_takeover(self, *, first: bool) -> None:
        if self._untold is None or self._took_over is None:
            return
        try:
            self._took_over(self._untold)
            self._untold = None
        except Exception as error:  # noqa: BLE001 - the lease is taken whether or not it is noted
            # One plain line: a restored database refuses the record until it is acknowledged.
            if first:
                _log.warning(
                    "the takeover of the write lease was not recorded (%s at %s)",
                    type(error).__name__,
                    where(error),
                )

    def held_in(self, conn: sqlite3.Connection) -> int | None:
        """The epoch this process holds the lease under, read in ``conn``'s transaction, or None
        if it does not hold it: by its own renewal, the row's holder and epoch, and its end."""
        mine = self._fresh()
        if mine is None:
            return None
        row = conn.execute(
            "SELECT holder, epoch, expires, beat FROM writes_lease WHERE id = 1"
        ).fetchone()
        now = self._wall()
        try:
            if (
                row is None
                or row[0] != self.holder
                or row[1] != mine
                or not float(row[2]) > now
                or not now >= float(row[3]) - _SLACK_SECONDS
            ):
                return None
        except (ValueError, TypeError):
            return None
        return int(row[1])

    def still_held(self, epoch: int, *, busy: float | None = None) -> bool:
        """Whether the lease is held now, under the same epoch. ``busy`` is how many seconds it
        waits for another writer, for a caller that must not be held up."""
        with self.db.transaction(busy=busy) as conn:
            return self.held_in(conn) == epoch

    def release(self) -> None:
        """Give the lease up at a clean stop, so the next server need not wait for it to end.
        This process counts itself out in any case; a row that cannot be written ends by itself.
        It waits :data:`RELEASE_BUSY_SECONDS` for a busy database."""
        with self._lock:
            self._mine = None
            try:
                with self.db.transaction(busy=RELEASE_BUSY_SECONDS) as conn:
                    conn.execute(
                        "UPDATE writes_lease SET expires = ? WHERE id = 1 AND holder = ?",
                        (self._wall() - self.margin, self.holder),
                    )
            except Exception:  # noqa: BLE001 - a stop must not fail on the way out
                _log.exception("the write lease was not released")

    async def run(
        self, changed: Callable[[bool], None], *, turn: Callable[[], object] | None = None
    ) -> None:
        """Keep asking for the lease, and call ``changed`` when this process gains or loses it,
        until cancelled. ``turn`` is what each turn does in a worker thread, :meth:`acquire` if
        not given. A lease that lapsed and was taken again between two turns counts as gained
        again, though it is held at both. No error ends the loop. After one that a turn does not
        expect,
        this process counts itself out. A ``changed`` that raised is called again at the next
        turn with what then holds, so it may hear the same value twice.

        The next turn is ``renew_every`` later, or sooner (:meth:`_pause`) where this one could
        not renew a lease that is still fresh."""
        # The epoch of which ``changed`` last heard, None for not held. A lease taken again
        # after a lapse has a new one.
        told: int | None = None
        while True:
            # A turn that asks for no renewal leaves this False.
            self.renewal_failed = False
            try:
                await anyio.to_thread.run_sync(turn or self.acquire)
            except Exception:  # noqa: BLE001 - the loop outlives whatever a turn meets
                _log.exception("the write lease was not renewed")
                self._mine = None
            epoch = self._fresh()
            if epoch != told:
                try:
                    changed(epoch is not None)
                    told = epoch
                except Exception:  # noqa: BLE001 - as above
                    _log.exception("a change of the write lease was not taken")
                    told = -1  # no epoch and not None: told again at the next turn
            await anyio.sleep(self._pause())

    def _pause(self) -> float:
        mine = self._mine
        if not self.renewal_failed or mine is None:
            return self.renew_every
        left = self.stale_after - (self._monotonic() - mine[1])
        if left <= 0:
            return self.renew_every
        # Half of what is left, but never so little that a failure at once becomes a busy loop.
        return min(self.renew_every, self.retry_every, max(left / 2, self.retry_every / 10))

    def _fresh(self) -> int | None:
        """The epoch of the last renewal, or None once it is stale."""
        mine = self._mine
        if mine is None or not self._monotonic() - mine[1] < self.stale_after:
            return None
        return mine[0]
