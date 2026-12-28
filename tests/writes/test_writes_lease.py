"""The writer lease on injected clocks."""

from __future__ import annotations

import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

import anyio
import pytest

from mcparr import db as database
from mcparr.writes import journal as journal_module
from mcparr.writes import lease as lease_module
from mcparr.writes.journal import Code, Refused, new_attempt
from mcparr.writes.lease import (
    RENEW_SECONDS,
    RETRY_SECONDS,
    STALE_SECONDS,
    Lease,
)
from writes.journal_rig import ENTRY, Rig, started


def _row(data_dir: Path) -> tuple[object, ...] | None:
    conn = sqlite3.connect(data_dir / "mcparr.db")
    try:
        found: tuple[object, ...] | None = conn.execute(
            "SELECT holder, epoch, expires, beat FROM writes_lease"
        ).fetchone()
        return found
    finally:
        conn.close()


def _pair(tmp_path: Path) -> tuple[Rig, Rig]:
    first = started(tmp_path)
    second = Rig(tmp_path, name="server-b", wall=first.wall, mono=first.mono)
    return first, second


def test_no_row_until_asked(tmp_path: Path) -> None:
    Rig(tmp_path)
    assert _row(tmp_path) is None


def test_one_holder_until_it_expires_and_the_margin_passes(tmp_path: Path) -> None:
    first, second = _pair(tmp_path)
    assert not second.lease.acquire()
    assert not second.lease.held
    assert second.refused().code is Code.LEASE
    first.advance(39.9)  # 30 s of life and 10 s of margin
    assert not second.lease.acquire()
    first.advance(0.1)
    assert second.lease.acquire()
    row = _row(tmp_path)
    assert row is not None
    assert row[:2] == ("server-b", 2)
    assert first.refused().code is Code.LEASE
    second.send()
    assert [r["epoch"] for r in second.journal.rows()] == [2]


def test_a_renewal_keeps_the_epoch_and_a_lapse_raises_it(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.advance(10)
    assert rig.lease.acquire()
    assert (_row(tmp_path) or ())[1] == 1
    rig.advance(25)  # stale, nobody else took it
    assert rig.lease.acquire()
    assert (_row(tmp_path) or ())[1] == 2


def test_a_change_recorded_before_a_lapse_is_not_sent_after_it(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = new_attempt()
    epoch = rig.journal.append_sending(attempt, ENTRY, rig.lease)
    rig.advance(25)
    assert rig.lease.acquire()
    assert rig.journal.fence(attempt, rig.lease, epoch) is False
    assert rig.journal.rows(attempt)[-1]["outcome"] == "unknown"


def test_a_stale_renewal_counts_the_holder_out_whatever_the_wall_clock_says(
    tmp_path: Path,
) -> None:
    rig = started(tmp_path)
    rig.mono.now += 19.9
    assert rig.lease.held
    rig.send()
    rig.mono.now += 0.1
    assert not rig.lease.held
    assert rig.refused().code is Code.LEASE


@pytest.mark.parametrize("step", [-6.0, 31.0])
def test_a_wall_clock_step_past_the_renewal_or_the_end_refuses(tmp_path: Path, step: float) -> None:
    rig = started(tmp_path)
    rig.wall.now += step
    assert rig.refused().code is Code.LEASE


def test_the_fence_settles_unknown_when_the_lease_is_gone(tmp_path: Path) -> None:
    first, second = _pair(tmp_path)
    attempt = new_attempt()
    epoch = first.journal.append_sending(attempt, ENTRY, first.lease)
    first.wall.now += 41
    assert second.lease.acquire()
    assert first.journal.fence(attempt, first.lease, epoch) is False
    last = first.journal.rows(attempt)[-1]
    assert last["outcome"] == "unknown"
    assert last["detail"] == "lease lost before the request was sent"


def test_a_fence_that_cannot_read_the_lease_refuses_and_records_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    attempt = new_attempt()
    epoch = rig.journal.append_sending(attempt, ENTRY, rig.lease)

    def locked(epoch: int, *, busy: float | None = None) -> bool:
        raise database.DatabaseError("busy")

    monkeypatch.setattr(rig.lease, "still_held", locked)
    with pytest.raises(Refused) as refused:
        rig.journal.fence(attempt, rig.lease, epoch)
    assert refused.value.code is Code.UNREAD
    assert rig.events() == ["sending"]
    assert rig.requests == []
    assert rig.journal.settle(attempt, "failed", detail="not sent")


def test_a_released_lease_is_free_at_once(tmp_path: Path) -> None:
    first, second = _pair(tmp_path)
    first.lease.release()
    assert not first.lease.held
    assert second.lease.acquire()
    first.lease.release()  # not the holder: nothing
    assert second.lease.held
    assert (_row(tmp_path) or ())[0] == "server-b"


def test_a_takeover_is_told_once(tmp_path: Path) -> None:
    first = started(tmp_path)
    second = Rig(tmp_path, name="server-b", wall=first.wall, mono=first.mono)
    second.lease = Lease(
        second.db,
        "server-b",
        wall=first.wall,
        monotonic=first.mono,
        took_over=second.journal.record_takeover,
    )
    first.advance(41)
    assert second.lease.acquire()
    assert second.lease.acquire()
    assert second.events() == ["lease"]


def test_a_takeover_that_cannot_be_recorded_is_still_a_takeover(tmp_path: Path) -> None:
    first = started(tmp_path)

    def broken(epoch: int) -> None:
        raise Refused(Code.UNWRITABLE, "full")

    other = Lease(first.db, "server-b", wall=first.wall, monotonic=first.mono, took_over=broken)
    first.advance(41)
    assert other.acquire()
    assert other.held


def test_what_is_held_is_read_while_a_renewal_waits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The journal reads it inside its transaction, and a renewal waits for that transaction: a
    lock shared by the two would stall both until the database gave up."""
    rig = started(tmp_path)
    renewal = threading.Thread(target=rig.lease.acquire)

    def check(conn: sqlite3.Connection) -> str | None:
        renewal.start()
        renewal.join(0.2)
        assert renewal.is_alive()  # it waits for this transaction
        started_at = time.monotonic()
        assert rig.lease.held_in(conn) == 1
        assert time.monotonic() - started_at < 1
        return None

    rig.send(check=check)
    renewal.join(10)
    assert rig.lease.held


def test_a_row_that_names_another_holder_is_not_held(tmp_path: Path) -> None:
    rig = started(tmp_path)
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        conn.execute("UPDATE writes_lease SET holder = 'someone-else'")
    assert rig.refused().code is Code.LEASE


@pytest.mark.parametrize("column", ["epoch", "expires"])
def test_a_row_edited_to_nonsense_is_not_taken_and_not_held(tmp_path: Path, column: str) -> None:
    rig = started(tmp_path)
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        conn.execute(f"UPDATE writes_lease SET {column} = 'x'")  # noqa: S608
    assert not rig.lease.acquire()
    assert rig.refused().code is Code.LEASE


def test_a_database_that_cannot_be_written_renews_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    monkeypatch.setattr(database, "BUSY_TIMEOUT_MS", 20)
    other = sqlite3.connect(tmp_path / "mcparr.db", isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        rig.mono.now += 15
        assert not rig.lease.acquire()
        assert rig.lease.held  # the last renewal is not stale yet
        rig.mono.now += 5
        assert not rig.lease.held
    finally:
        other.close()


@pytest.mark.parametrize(("ttl", "stale", "margin"), [(30, 30, 10), (30, 0, 10), (30, 20, -1)])
def test_a_lease_that_would_outlive_itself_is_refused(
    tmp_path: Path, ttl: float, stale: float, margin: float
) -> None:
    with pytest.raises(ValueError, match="before it expires"):
        Lease(Rig(tmp_path).db, "x", ttl=ttl, stale_after=stale, margin=margin)


@pytest.mark.anyio
async def test_the_renewal_loop_tells_of_a_gain_and_a_loss(tmp_path: Path) -> None:
    first = started(tmp_path)
    lease = Lease(first.db, "server-b", wall=first.wall, monotonic=first.mono, renew_every=0.01)
    seen: list[bool] = []

    async def until(count: int) -> None:
        with anyio.fail_after(10):
            while len(seen) < count:
                await anyio.sleep(0.01)

    async with anyio.create_task_group() as group:
        group.start_soon(lease.run, seen.append)
        await anyio.sleep(0.05)
        assert seen == []
        first.advance(41)
        await until(1)
        first.advance(41)
        assert first.lease.acquire()
        await until(2)
        group.cancel_scope.cancel()
    assert seen == [True, False]


def test_a_release_that_cannot_be_written_is_logged_and_counts_the_holder_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig = started(tmp_path)

    def broken() -> float:
        raise database.DatabaseError("busy")

    monkeypatch.setattr(rig.db, "transaction", broken)
    rig.lease.release()
    assert not rig.lease.held
    assert "not released" in caplog.text


@pytest.mark.anyio
async def test_the_renewal_loop_outlives_an_error_and_counts_itself_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(tmp_path)
    lease = Lease(rig.db, "server-a", wall=rig.wall, monotonic=rig.mono, renew_every=0.01)
    real = lease.acquire
    failing = False
    turns = 0

    def acquire() -> bool:
        nonlocal turns
        turns += 1
        if failing:
            raise RuntimeError("unexpected")
        return real()

    monkeypatch.setattr(lease, "acquire", acquire)
    seen: list[bool] = []

    async def until(count: int) -> None:
        with anyio.fail_after(10):
            while len(seen) < count:
                await anyio.sleep(0.01)

    async with anyio.create_task_group() as group:
        group.start_soon(lease.run, seen.append)
        await until(1)
        failing = True
        await until(2)
        assert not lease.held
        failing = False
        await until(3)
        group.cancel_scope.cancel()
    assert seen == [True, False, True]
    assert "not renewed" in caplog.text
    ended = turns
    await anyio.sleep(0.05)
    assert turns == ended


@pytest.mark.anyio
async def test_a_callback_that_raises_is_told_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(tmp_path)
    lease = Lease(rig.db, "server-a", wall=rig.wall, monotonic=rig.mono, renew_every=0.01)
    seen: list[bool] = []

    def changed(held: bool) -> None:
        seen.append(held)
        if len(seen) == 1:
            raise RuntimeError("unexpected")

    async with anyio.create_task_group() as group:
        group.start_soon(lease.run, changed)
        with anyio.fail_after(10):
            while len(seen) < 2:
                await anyio.sleep(0.01)
        await anyio.sleep(0.05)
        group.cancel_scope.cancel()
    assert seen == [True, True]
    assert "not taken" in caplog.text


# --- a renewal that fails ------------------------------------------------------------------------


# Real seconds, for a loop that no longer calls sleep, which is what ends these tests.
LOOP_LIMIT = 20.0


class _Ended(Exception):
    pass


@pytest.mark.anyio
async def test_only_a_failed_renewal_of_a_fresh_lease_is_tried_again_soon(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig = Rig(tmp_path)
    lease = Lease(rig.db, "server-a", wall=rig.wall, monotonic=rig.mono)
    real = rig.db.transaction
    busy = False

    def transaction(*, busy_wait: float | None = None, **kwargs: float | None) -> object:
        if busy:
            raise database.DatabaseError("busy")
        return real(**kwargs)

    monkeypatch.setattr(rig.db, "transaction", transaction)

    def hold(value: bool) -> None:
        nonlocal busy
        busy = value

    def stale() -> None:
        rig.mono.now += STALE_SECONDS

    def another_holds() -> None:
        hold(False)
        with real() as conn:
            conn.execute("UPDATE writes_lease SET holder = 'other', expires = ?", (2e12,))

    # What happens before each turn, whether it asks for the lease, and the pause after it.
    steps = [
        (None, True, RENEW_SECONDS),
        (lambda: hold(True), True, RETRY_SECONDS),
        (None, True, RETRY_SECONDS),
        # A turn that asks for nothing, as at a stop or once switched off.
        (None, False, RENEW_SECONDS),
        (stale, True, RENEW_SECONDS),
        (lambda: hold(False), True, RENEW_SECONDS),
        (another_holds, True, RENEW_SECONDS),
    ]
    pauses: list[float] = []
    at = 0

    def turn() -> None:
        before, asks, _ = steps[at]
        if before is not None:
            before()
        if asks:
            lease.acquire()

    async def sleep(seconds: float) -> None:
        nonlocal at
        pauses.append(seconds)
        at += 1
        if at == len(steps):
            raise _Ended

    monkeypatch.setattr(anyio, "sleep", sleep)
    with pytest.raises(_Ended), anyio.fail_after(LOOP_LIMIT):
        await lease.run(lambda held: None, turn=turn)
    assert pauses == [pause for _, _, pause in steps]
    # Once for the whole run of failures.
    assert [r.getMessage() for r in caplog.records].count(
        "the write lease was not renewed (DatabaseError)"
    ) == 1


# A wait of 2 s takes longer than that, and the first failure also writes a log row.
@pytest.mark.parametrize("wait", [0.0, 2.0, 2.1, 2.3, 2.6, 3.0])
@pytest.mark.parametrize(("free_at", "epoch"), [(13.0, 1), (19.4, 1), (19.8, 1), (20.2, 2)])
@pytest.mark.anyio
async def test_a_database_free_again_before_the_limit_keeps_the_epoch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: float, free_at: float, epoch: int
) -> None:
    """``free_at`` is when the database is let go, in seconds after the renewal that worked, and
    ``wait`` how long each try waits for it."""
    rig = Rig(tmp_path)
    lease = Lease(rig.db, "server-a", wall=rig.wall, monotonic=rig.mono)
    assert lease.acquire()
    free = rig.mono.now + free_at
    real = rig.db.transaction
    tries = 0

    def pass_time(seconds: float) -> None:
        rig.mono.now += seconds
        rig.wall.now += seconds

    def transaction(*, busy: float | None = None) -> object:
        nonlocal tries
        tries += 1
        # The hold begins just before the renewal at 10 s.
        if rig.mono.now + wait < free:
            pass_time(wait)
            raise database.DatabaseError("busy")
        pass_time(max(free - rig.mono.now, 0))
        return real(busy=busy)

    async def sleep(seconds: float) -> None:
        pass_time(seconds)
        if rig.mono.now >= free and not lease.renewal_failed and tries:
            raise _Ended

    pass_time(RENEW_SECONDS)
    monkeypatch.setattr(rig.db, "transaction", transaction)
    monkeypatch.setattr(anyio, "sleep", sleep)
    with pytest.raises(_Ended), anyio.fail_after(LOOP_LIMIT):
        await lease.run(lambda held: None)
    assert (_row(tmp_path) or ())[1] == epoch
    # Failures that come at once are not tried in a busy loop.
    assert tries <= 30


# A tenth of the real times: renewals every 1 s, stale after 2 s. The hold begins just before a
# renewal, so it ends 0.9 s plus its length after the renewal before. The lease's clocks and its
# pauses are simulated, so a machine that stalls changes nothing; the hold is SQLite's own.
@pytest.mark.anyio
@pytest.mark.parametrize(("hold", "epoch"), [(0.3, 1), (0.95, 1), (1.6, 2)])
async def test_a_held_database_across_a_renewal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, hold: float, epoch: int
) -> None:
    busy_wait = 0.2
    monkeypatch.setattr(lease_module, "RENEW_BUSY_SECONDS", busy_wait)
    rig = Rig(tmp_path)
    lease = Lease(
        rig.db,
        "server-a",
        ttl=3,
        renew_every=1.0,
        stale_after=2.0,
        retry_every=0.1,
        wall=rig.wall,
        monotonic=rig.mono,
    )
    other = sqlite3.connect(tmp_path / "mcparr.db", isolation_level=None, check_same_thread=False)
    began = rig.mono.now
    # When the other connection takes the database, and when it lets it go.
    holds = [(began + 0.9, "BEGIN IMMEDIATE"), (began + 0.9 + hold, "ROLLBACK")]
    tries_while_held = 0
    pauses = 0
    busies: list[float | None] = []
    seen: list[bool] = []

    def pass_time(seconds: float) -> None:
        end = rig.mono.now + seconds
        while holds and holds[0][0] <= end:
            at, statement = holds.pop(0)
            rig.wall.now += at - rig.mono.now
            rig.mono.now = at
            other.execute(statement)
        rig.wall.now += end - rig.mono.now
        rig.mono.now = end

    real = rig.db.transaction

    def transaction(*, busy: float | None = None) -> object:
        nonlocal tries_while_held
        busies.append(busy)
        if other.in_transaction:
            tries_while_held += 1
            pass_time(busy_wait)  # a try waits this long, and the database may be let go in it
        return real(busy=busy_wait)  # whatever was asked, so that a wrong wait cannot hang

    async def sleep(seconds: float) -> None:
        nonlocal pauses
        pauses += 1
        assert pauses < 500, "the renewal loop does not pause"
        pass_time(seconds)
        assert rig.mono.now < began + 30, "the lease was not held again"
        if not holds and lease.held and (_row(tmp_path) or ())[1:2] == (epoch,):
            raise _Ended

    monkeypatch.setattr(rig.db, "transaction", transaction)
    monkeypatch.setattr(anyio, "sleep", sleep)
    try:
        with pytest.raises(_Ended), anyio.fail_after(LOOP_LIMIT):
            await lease.run(seen.append)
    finally:
        other.close()
    assert set(busies) == {busy_wait}  # no renewal waits longer for a busy database
    # No tight loop: the tries while it was held are a retry apart at the least.
    assert 0 < tries_while_held <= 2 + hold / 0.3
    assert seen == ([True] if epoch == 1 else [True, False, True])


def test_a_takeover_not_recorded_is_tried_again_after_each_renewal(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    first = started(tmp_path)
    told: list[int] = []

    def took_over(epoch: int) -> None:
        told.append(epoch)
        if len(told) < 3:
            raise Refused(Code.UNWRITABLE, "fake")

    other = Lease(first.db, "server-b", wall=first.wall, monotonic=first.mono, took_over=took_over)
    first.advance(41)
    for _ in range(5):
        assert other.acquire()
    assert told == [2, 2, 2]
    [record] = [r for r in caplog.records if "takeover" in r.getMessage()]
    assert record.levelno == logging.WARNING
    assert record.exc_info is None
    assert "(Refused at " in record.getMessage()
    assert "fake" not in record.getMessage()


@pytest.mark.parametrize("wait", [0.25, None])
def test_the_wait_asked_for_is_the_wait_of_the_read_of_the_lease(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wait: float | None
) -> None:
    rig = started(tmp_path)
    attempt = new_attempt()
    epoch = rig.journal.append_sending(attempt, ENTRY, rig.lease)
    waits: list[float | None] = []
    transaction = rig.lease.db.transaction

    def waiting(*, busy: float | None = None) -> Any:
        waits.append(busy)
        return transaction(busy=busy)

    monkeypatch.setattr(rig.lease.db, "transaction", waiting)
    assert rig.journal.fence(attempt, rig.lease, epoch, wait=wait)
    assert waits == [wait]


def test_a_takeover_recorded_late_says_when_it_was(tmp_path: Path) -> None:
    first = started(tmp_path)
    second = first.journal
    second.record_takeover(2, taken_at=first.wall() - 1)
    second.record_takeover(3, taken_at=1_700_000_000.0)
    found = [r["detail"] for r in second.rows() if r["event"] == "lease"]
    assert found == [None, "taken over at 2023-11-14 22:13:20 UTC"]


def test_the_time_of_a_takeover_is_kept_for_a_late_record(tmp_path: Path) -> None:
    first = started(tmp_path)
    other = Lease(first.db, "server-b", wall=first.wall, monotonic=first.mono)
    assert other.taken_at is None
    first.advance(41)
    assert other.acquire()
    at = first.wall()
    assert other.taken_at == at
    first.advance(5)
    assert other.acquire()
    assert other.taken_at == at


def test_a_takeover_whose_head_was_not_written_is_recorded_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    first = started(tmp_path)
    journal = first.journal
    journal.record_takeover(2)
    write = journal_module._write_head

    def full(*args: Any) -> None:
        monkeypatch.setattr(journal_module, "_write_head", write)
        raise OSError("fake: full")

    monkeypatch.setattr(journal_module, "_write_head", full)
    journal.record_takeover(3)  # the row is stored: nothing to try again
    assert [r["epoch"] for r in journal.rows() if r["event"] == "lease"] == [2, 3]


def test_a_renewal_that_fails_again_after_one_that_worked_is_logged_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    lease = started(tmp_path).lease
    transaction = lease.db.transaction

    def busy(**_: Any) -> Any:
        raise database.DatabaseError("fake: busy")

    def lines() -> int:
        return sum("was not renewed" in r.getMessage() for r in caplog.records)

    for failures in (1, 2):
        monkeypatch.setattr(lease.db, "transaction", busy)
        assert not lease.acquire()
        assert not lease.acquire()
        assert lines() == failures
        monkeypatch.setattr(lease.db, "transaction", transaction)
        assert lease.acquire()
