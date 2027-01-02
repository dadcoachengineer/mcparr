"""What runs actions in a server process: the writer lease, the settling of changes, the
previews (:mod:`mcparr.writes.preview`), the confirmations (:mod:`mcparr.writes.confirm`) and the
questions to a person (:mod:`mcparr.writes.person`).

A service makes one :class:`Harness` where changes are possible, and none in a process that only
serves ``--stdio``. Its tasks are started only where an action is registered.

The lease is asked for only while ``writes.enabled`` is on, so an installation that has not
switched changes on writes no lease row.

:meth:`Harness.close` is the end of a server: every question to a person that is still open ends,
and the tasks end, so that nothing takes the lease again; then a change still under way is waited
for, and the ends of changes and questions still waiting are tried once more, each for a short
time; then the lease is given up, unless a change may still be
on its way. The lease then ends by itself, after its term and its margin.
"""

from __future__ import annotations

import contextlib
import logging
import time
from collections.abc import Awaitable, Callable, Iterator
from dataclasses import replace
from typing import TYPE_CHECKING, Final

import anyio
import anyio.to_thread

from mcparr.applog import brief_writes
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.writes.changes import RECORD_WAIT_SECONDS
from mcparr.writes.classes import Confirmer
from mcparr.writes.confirm import Confirms
from mcparr.writes.elicit import ONE_AT_A_TIME, run_sweeper
from mcparr.writes.journal import (
    HEALTH_CLOCK,
    HEALTH_JOURNAL,
    HEALTH_LOCK,
    SETTLE_EVERY_SECONDS,
    Settler,
)
from mcparr.writes.lease import Lease
from mcparr.writes.limits import Limits, LimitSettings
from mcparr.writes.person import PersonConfirms
from mcparr.writes.preview import HEALTH_LIMITS, Call, Previews, Reply, ToAsk, ToSend
from mcparr.writes.token import PreviewStore
from mcparr.writes.where import where

if TYPE_CHECKING:
    from mcparr.service import McpService

_log = logging.getLogger("mcparr.writes.harness")

HEALTH_LEASE: Final = "writes:lease"
HEALTH_PENDING: Final = "writes:pending"
# stack_health gives every health message to every assistant: no tool, instance, token, number
# or time in them.
LEASE_MESSAGE: Final = "changes are not available on this server now; MCParr's log says why"
STANDBY_MESSAGE: Final = (
    "another MCParr server on this data directory makes the changes; this one takes over when "
    "that one stops"
)
HEALTH_BUSY: Final = "writes:busy"
BUSY_MESSAGE: Final = (
    "changes cannot be made: the journal of changes has not answered for a while; another "
    "MCParr process on this data directory may be hanging, so end or restart it"
)
# How long the journal has to be silent before that is said: longer than it is ever busy.
BUSY_AFTER_SECONDS: Final = 15.0
HEALTH_RESTORED: Final = "writes:restored"
RESTORED_MESSAGE: Final = (
    "changes are paused after a restored backup; Home and the Changes page say until when"
)
PENDING_MESSAGE: Final = (
    "the journal does not hold the end of a change or of a question to a person; "
    "look in the app before changing it again"
)
# How long the record of a takeover waits for each of the journal's locks: it is written inside
# a turn of the lease, which close() waits for.
TAKEOVER_WAIT_SECONDS: Final = RECORD_WAIT_SECONDS
# What the log says when the lease cannot be had, and once the database answers again.
HELD_ELSEWHERE: Final = (
    "no action is offered: this server does not hold the write lease (another server on this "
    "data directory may hold it)"
)
DATABASE_BUSY: Final = (
    "no action is offered: the write lease was not renewed, as MCParr's database is busy or "
    "cannot be written"
)
DATABASE_WAS_BUSY: Final = (
    "for a time no action was offered: MCParr's database was busy or could not be written, so "
    "the write lease was not renewed"
)
# How long close() waits for the last writes before it goes on to give the lease up. A stop has
# little time left by then (mcparr.stop), and one write can wait seconds for a busy database.
LAST_RETRY_SECONDS: Final = 1.0
# The threads for what follows a change: the write of its end and the looks after it.
END_THREADS: Final = 2
# How long close() waits for a change under way to have its end recorded.
LAST_APPLY_SECONDS: Final = 1.0


class Harness:
    """One server's lease, its settler, its previews and the count of changes being made."""

    def __init__(self, service: McpService, *, db: Database, health: Health) -> None:
        """Make the lease, the settler, the limits and the store of previews. It touches no
        disk."""
        self._service = service
        self._health = health
        journal = service.journal
        # The holder is the journal's process name: recovery leaves the holder's changes alone.
        self.lease = Lease(
            db,
            journal.process,
            took_over=self._record_takeover,
        )
        # The threads of what follows a change: its end and the looks after it.
        self.ending = anyio.CapacityLimiter(END_THREADS)
        self.settler = Settler(
            journal, on_give_up=self._dropped_end, on_written=self._late_end, limiter=self.ending
        )
        # The outcomes a retry wrote that Status and the limits have not looked at yet.
        self._late: set[str] = set()
        self.limits = Limits(
            db,
            settings=lambda: LimitSettings.read(service.runtime.writes.limits),
            health=health,
        )
        # A longer preview time counts after a restart; the answer names a shorter one at once.
        self.store = PreviewStore(preview_seconds=service.runtime.writes.preview_minutes * 60)
        self.previews = Previews(
            service,
            db=db,
            health=health,
            journal=journal,
            lease=self.lease,
            limits=self.limits,
            store=self.store,
        )
        self.confirms = Confirms(
            service,
            self.previews,
            health=health,
            journal=journal,
            lease=self.lease,
            limits=self.limits,
            store=self.store,
            settler=self.settler,
            ending=self.ending,
            applying=self.applying,
            tell_pending=self.tell_pending,
        )
        self.person = PersonConfirms(
            service,
            self.previews,
            self.confirms,
            journal=journal,
            limits=self.limits,
            store=self.store,
            tell_pending=self.tell_pending,
        )
        self.previews.end_voided = lambda gate: self.person.end_voided(gate.principal, gate.tier)
        self.last_apply_seconds = LAST_APPLY_SECONDS
        self._idle: anyio.Event | None = None
        self.settle_every = SETTLE_EVERY_SECONDS
        self.last_retry_seconds = LAST_RETRY_SECONDS
        self._applying = 0
        self._dropped = False
        self._blocked = False
        self._turn_failed = False
        self._restore_unread = False
        # What the log last said of it, and whether its row has yet to reach the database.
        self._said: str | None = None
        self._owed = False
        self._closed = False
        self._scopes: list[anyio.CancelScope] = []
        self._lease_ended: anyio.Event | None = None

    def _record_takeover(self, epoch: int) -> None:
        self._service.journal.record_takeover(
            epoch, wait=TAKEOVER_WAIT_SECONDS, taken_at=self.lease.taken_at
        )

    def tell_journal(self, shut_for: float) -> None:
        """Bring ``writes:busy`` up to date, for a journal that has taken no change for
        ``shut_for`` seconds. Only the server that holds the lease says it, and only where no
        other message of the journal says why."""
        said = {m.key for m in self._health.messages()}
        if (
            shut_for >= BUSY_AFTER_SECONDS
            and self.lease.held
            and not said & {HEALTH_JOURNAL, HEALTH_LOCK, HEALTH_CLOCK}
        ):
            self._health.set(HEALTH_BUSY, Severity.WARNING, BUSY_MESSAGE)
        else:
            self._health.clear(HEALTH_BUSY)

    def restore_left(self) -> float | None:
        """Seconds until the pause after a restored backup ends, or None: none is said where
        nothing is switched on. Status and the Changes page both ask here. It reads the disk:
        call it from a worker thread."""
        runtime = self._service.runtime
        if not runtime.writes.wants_changes:
            return None
        actions = self._service.actions.actions.values()
        person = any(
            action.may_ask
            or self.previews.confirmer_of(action, runtime, plan=None) is Confirmer.PERSON
            for action in actions
        )
        return self.limits.restore_left({action.cls for action in actions}, person=person)

    async def answer(self, call: Call) -> Reply:
        """The answer to a call of an action: its preview, with a code its confirmation, what
        came of asking a person, or of a change the owner lets run without a question."""
        if call.confirms:
            return await self.confirms.answer(call)
        if call.answers:
            return await self.person.resume(call)
        try:
            found = await self._previewed(call)
            # Refused, and not about an item: its items are not to be sent one by one either.
            several = call.together is not None and found.outcome != "ok"
        finally:
            # However the call ends, a cancel too.
            self.previews.end_together(call, held=True)
        if several and ONE_AT_A_TIME not in found.text:
            # After a list it has a line of its own, not the end of the last entry's.
            between = "\n" if "\n" in found.text else " "
            return replace(found, text=f"{found.text}{between}{ONE_AT_A_TIME}")
        return found

    async def _previewed(self, call: Call) -> Reply:
        """The answer to a call that has no code and brings no answer to a question."""
        found = await self.previews.answer(call)
        if isinstance(found, ToSend):  # before ToAsk, which it is a kind of
            return await self.confirms.at_once(call, found)
        if isinstance(found, ToAsk):
            return await self.person.answer(call, found)
        return found

    # --- changes being made --------------------------------------------------------------------

    @property
    def in_flight(self) -> int:
        """How many changes may be on their way to an app now."""
        return self._applying

    @contextlib.contextmanager
    def applying(self) -> Iterator[None]:
        """Count one change as on its way. Enter before it is recorded as about to be sent and
        leave after its end is settled. Use it on the event loop only."""
        self._applying += 1
        try:
            yield
        finally:
            self._applying -= 1
            if not self._applying and self._idle is not None:
                self._idle.set()

    # --- health ----------------------------------------------------------------------------------

    def tell_pending(self) -> None:
        """Bring ``writes:pending`` up to date: set while the end of a change or of a question
        waits to be written, and for good once one was dropped. It does not block."""
        if self._dropped or self.settler.pending or self.person.pending:
            self._health.set(HEALTH_PENDING, Severity.ERROR, PENDING_MESSAGE)
        else:
            self._health.clear(HEALTH_PENDING)

    def _late_end(self, outcome: str) -> None:
        self._late.add(outcome)

    async def _tell_late_ends(self) -> None:
        """What a change tells after its end is written, for one that a retry wrote: the unknown
        ones on Home, and the limits. It reads the journal off the loop."""
        late, self._late = self._late, set()
        if not late:
            return
        try:
            if "unknown" in late:
                await anyio.to_thread.run_sync(
                    self._service.journal.tell_unknown, limiter=self.ending
                )
            await anyio.to_thread.run_sync(self.limits.observe, limiter=self.ending)
        except Exception as error:  # noqa: BLE001 - the ends are recorded all the same
            _log.warning(
                "the journal was not looked at after a late end (%s at %s)",
                type(error).__name__,
                where(error),
            )

    def _dropped_end(self, attempt: str, outcome: str) -> None:
        self._dropped = True
        self.tell_pending()

    # --- the tasks -------------------------------------------------------------------------------

    async def run_lease(self) -> None:
        """Keep the lease while changes are switched on, until :meth:`close`. The clients are
        told that the tool list changed when the lease is won or lost, and when it lapsed and was
        won again between two turns."""
        self._lease_ended = anyio.Event()
        try:
            await self._until_closed(self._keep_lease)
        finally:
            self._lease_ended.set()

    async def run_sweeper(self) -> None:
        """Record the questions to a person that run out without an answer, until
        :meth:`close`. It sweeps nothing before the first question."""
        await self._until_closed(self._keep_sweeping)

    async def _keep_sweeping(self) -> None:
        await self.person.asked.wait()
        await run_sweeper(self.store, self.person.expired)

    async def run_settler(self) -> None:
        """Write the ends of changes that could not be written, until :meth:`close`."""
        await self._until_closed(self._keep_settling)

    async def _until_closed(self, task: Callable[[], Awaitable[None]]) -> None:
        if self._closed:
            return
        with anyio.CancelScope() as scope:
            self._scopes.append(scope)
            await task()

    async def _keep_lease(self) -> None:
        async with anyio.create_task_group() as group:

            def changed(held: bool) -> None:
                group.start_soon(self._tell_clients)

            await self.lease.run(changed, turn=self._lease_turn)

    def _lease_turn(self) -> None:
        """One turn of the lease loop, in a worker thread."""
        # Once a stop began, the lease is neither taken nor renewed nor given up here: close()
        # gives it up, or it runs out.
        if self._service.stopping:
            return
        wanted = self._service.runtime.writes.enabled
        # close() waits for this turn: a held database must not hold its log rows up too.
        with brief_writes():
            self._renew(wanted)

    def _renew(self, wanted: bool) -> None:
        failed = True
        try:
            # Switched off with a change on its way: kept until that change has ended, so that
            # no other server sends meanwhile.
            if wanted or (self._applying and self.lease.held):
                self.lease.acquire()
            elif self.lease.held:
                self.lease.release()
            failed = False
        finally:
            self._turn_failed = failed
            self._tell_lease(wanted)
        self._tell_restore()

    def _release(self) -> None:
        with brief_writes():
            self.lease.release()

    def _tell_restore(self) -> None:
        """Bring ``writes:restored`` up to date. It goes by itself when the pause ends."""
        # A database that is busy is left to the next turn.
        if self.lease.renewal_failed:
            return
        # A note of a pause is never worth the lease, which a raise here would end.
        try:
            left = self.restore_left()
        except Exception as error:  # noqa: BLE001 - said once, and looked for again next turn
            if not self._restore_unread:
                _log.warning(
                    "the pause after a restored backup was not looked at (%s at %s)",
                    type(error).__name__,
                    where(error),
                )
            self._restore_unread = True
            return
        self._restore_unread = False
        if left is None:
            self._health.clear(HEALTH_RESTORED)
        else:
            self._health.set(
                HEALTH_RESTORED, Severity.WARNING, RESTORED_MESSAGE, until=time.time() + left
            )

    def _tell_lease(self, wanted: bool) -> None:
        # Switched off: what the limits said of changes is over.
        if not self._service.runtime.writes.wants_changes:
            self._health.clear(HEALTH_LIMITS)
        blocked = wanted and not self.lease.held
        # A turn that ended in an error cannot say who holds the lease either.
        busy = self._turn_failed or self.lease.renewal_failed
        if not blocked:
            self._health.clear(HEALTH_LEASE)
            self._said = None
        else:
            said = DATABASE_BUSY if busy else HELD_ELSEWHERE
            if said != self._said:
                _log.warning(said)
                self._said = said
            # A server that waits for another to stop works as intended.
            if busy:
                self._health.set(HEALTH_LEASE, Severity.WARNING, LEASE_MESSAGE)
            else:
                self._health.set(HEALTH_LEASE, Severity.INFO, STANDBY_MESSAGE)
        self._blocked = blocked
        # A row written while the database is busy is likely lost: what Status points to is
        # written again once it answers.
        if blocked and busy:
            self._owed = True
        elif blocked:
            # HELD_ELSEWHERE has just said why, now that the database answers.
            self._owed = False
        elif self._owed:
            _log.warning(DATABASE_WAS_BUSY)
            self._owed = False

    async def _tell_clients(self) -> None:
        try:
            await self._service.notify_tools_changed()
        except Exception:  # noqa: BLE001 - a client's trouble must not end the lease loop
            _log.exception("the clients were not told that the tool list changed")

    async def _keep_settling(self) -> None:
        while True:
            await anyio.sleep(self.settle_every)
            await self._retry_ends()

    async def _retry_changes(self) -> None:
        try:
            await self.settler.retry()
        except Exception:  # noqa: BLE001 - the server goes on, and the next turn tries again
            _log.exception("the ends of changes were not written")

    async def _retry_ends(self) -> None:
        # Side by side: a write of one that waits for the database holds no other back.
        async with anyio.create_task_group() as group:
            group.start_soon(self._retry_changes)
            group.start_soon(self.person.write_ends)
        # Before the pending message goes: Status never shows neither.
        await self._tell_late_ends()
        self.tell_pending()

    # --- the end ---------------------------------------------------------------------------------

    async def close(self) -> None:
        """End the tasks, try once more to write what waits and give the lease up, unless a
        change is on its way. A cancel does not cut this short. Errors are logged.

        The ends of the open questions are begun first, in a thread of their own, so that nothing
        below holds them back.

        What it waits for, in this order: a lease turn under way (a renewal, and for a takeover
        its record, :data:`TAKEOVER_WAIT_SECONDS` for each lock); the last writes, for
        :data:`LAST_RETRY_SECONDS` at most; the release, which leaves the lease to run out where
        it cannot be written. The turn and the release each wait
        :data:`~mcparr.writes.lease.RENEW_BUSY_SECONDS` or
        :data:`~mcparr.writes.lease.RELEASE_BUSY_SECONDS` for a busy database, and as little
        for their log rows. It returns once every write it began has ended: a write of the
        journal can wait longer, and the stop's own limit (mcparr.stop) then ends the
        process."""
        self._closed = True
        self.person.end_all()
        with anyio.CancelScope(shield=True):
            for scope in self._scopes:
                scope.cancel()
            await self._finish()

    async def _finish(self) -> None:
        """What :meth:`close` waits for."""
        asked = anyio.Event()
        written = anyio.Event()

        async def end_questions() -> None:
            await self.person.write_ends()
            asked.set()

        async def last_retry() -> None:
            await self._retry_changes()
            await self._tell_late_ends()
            await asked.wait()
            # A question whose row was still being stored when the first look was taken.
            await self.person.write_ends()
            self.tell_pending()
            written.set()

        async with anyio.create_task_group() as group:
            group.start_soon(end_questions)
            # A renewal under way is waited for: it would take back a lease given up below.
            if self._lease_ended is not None:
                await self._lease_ended.wait()
            # A change under way records its own end, which the stop's time may allow.
            if self._applying:
                self._idle = anyio.Event()
                with anyio.move_on_after(self.last_apply_seconds):
                    await self._idle.wait()
            group.start_soon(last_retry)
            with anyio.move_on_after(self.last_retry_seconds):
                await written.wait()
            if self.lease.held and not self._applying:
                await anyio.to_thread.run_sync(self._release)
            # A write still waiting for the database holds the return, not the release.
            group.cancel_scope.cancel()
