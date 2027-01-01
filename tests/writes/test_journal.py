"""The journal of changes: what is recorded, what shows an edit, what age removes, and every way
it refuses."""

from __future__ import annotations

import contextlib
import fcntl
import json
import logging
import os
import sqlite3
import stat
import threading
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace

import anyio
import pytest

from mcparr import db as database
from mcparr.db import Database
from mcparr.health import Severity
from mcparr.writes import journal as module
from mcparr.writes.journal import (
    HEAD_FILE,
    KEY_FILE,
    WITHHELD,
    Code,
    Entry,
    Journal,
    Problem,
    Refused,
    Settler,
    new_attempt,
    verify,
)
from writes.journal_rig import ENTRY, SECRET, Rig, hand_edit, started

DAY = 86_400.0


def _tables(data_dir: Path) -> dict[str, int]:
    conn = sqlite3.connect(data_dir / "mcparr.db")
    try:
        return {
            name: conn.execute(f"SELECT COUNT(*) FROM {name}").fetchone()[0]  # noqa: S608
            for name in ("journal", "journal_anchor", "writes_lease", "writes_snapshot")
        }
    finally:
        conn.close()


# --- nothing until the first real need ----------------------------------------------------------


def test_opening_checking_and_verifying_make_nothing(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    assert not rig.journal.exists()
    assert rig.journal.check().empty
    assert verify(tmp_path).empty
    assert rig.journal.recover() == 0
    assert rig.journal.prune().removed == 0
    assert not rig.lease.held
    assert _tables(tmp_path) == dict.fromkeys(_tables(tmp_path), 0)
    assert not (tmp_path / KEY_FILE).exists()
    assert not (tmp_path / HEAD_FILE).exists()


def test_a_refused_change_makes_no_key_no_head_and_no_row(tmp_path: Path) -> None:
    rig = Rig(tmp_path)  # no lease taken
    assert rig.refused().code is Code.LEASE
    assert not (tmp_path / KEY_FILE).exists()
    assert not (tmp_path / HEAD_FILE).exists()
    assert _tables(tmp_path)["journal"] == 0


def test_a_database_from_before_the_journal_gains_its_tables(tmp_path: Path) -> None:
    database.Database(tmp_path / "mcparr.db")
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        for name in ("journal", "journal_anchor", "writes_lease", "writes_snapshot"):
            conn.execute(f"DROP TABLE {name}")
        conn.execute("INSERT INTO meta (key, value) VALUES ('kept', 'yes')")
    for _ in range(2):
        database.Database(tmp_path / "mcparr.db")
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        triggers = conn.execute(
            "SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'journal'"
        ).fetchall()
        assert sorted(name for (name,) in triggers) == [
            "journal_no_delete",
            "journal_no_replace",
            "journal_no_update",
        ]
        assert conn.execute("SELECT value FROM meta WHERE key = 'kept'").fetchone() == ("yes",)
        version = conn.execute("SELECT value FROM meta WHERE key = 'schema_version'").fetchone()
        assert version == ("2",)
    assert _tables(tmp_path) == dict.fromkeys(_tables(tmp_path), 0)


# --- a change on record -------------------------------------------------------------------------


def test_a_change_is_two_rows_in_a_chain_with_a_private_key_and_head(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send(settle="applied")
    sent, settled = rig.journal.rows(attempt)
    assert (sent["event"], settled["event"], settled["outcome"]) == (
        "sending",
        "settled",
        "applied",
    )
    assert sent["epoch"] == 1
    assert sent["process"] == "server-a"
    assert settled["tool"] == "fake_set"
    assert settled["token_id"] == "t_fake"
    assert sent["prev"] == "0" * 64
    assert settled["prev"] == sent["mac"]
    for name in (KEY_FILE, HEAD_FILE):
        assert stat.S_IMODE((tmp_path / name).stat().st_mode) == 0o600
    report = verify(tmp_path)
    assert report.problem is None
    assert report.rows == 2
    assert report.head == report.newest
    assert rig.requests == [attempt]


def test_a_settled_attempt_is_not_settled_again_and_an_unsent_one_never(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send(settle="applied")
    assert rig.journal.settle(attempt, "failed") is False
    with pytest.raises(Refused):
        rig.journal.settle(new_attempt(), "applied")
    with pytest.raises(ValueError, match="not an outcome"):
        rig.journal.settle(attempt, "fine")
    assert rig.events() == ["sending", "settled"]


def test_an_attempt_is_sent_once(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send()
    with pytest.raises(Refused) as caught:
        rig.journal.append_sending(attempt, ENTRY, rig.lease)
    assert caught.value.code is Code.ATTEMPT
    with pytest.raises(Refused):
        rig.journal.append_sending("not-an-id", ENTRY, rig.lease)
    assert rig.events() == ["sending"]


def test_the_callers_check_counts_in_the_same_transaction_and_can_refuse(tmp_path: Path) -> None:
    rig = started(tmp_path)

    def one_only(conn: sqlite3.Connection) -> str | None:
        assert conn.in_transaction
        count = conn.execute("SELECT COUNT(*) FROM journal WHERE event = 'sending'").fetchone()
        return "A limit was reached for this class." if count[0] >= 1 else None

    rig.send(check=one_only)
    error = rig.refused(check=one_only)
    assert error.code is Code.CHECK
    assert str(error) == "A limit was reached for this class."
    assert rig.events() == ["sending"]


def test_a_check_that_ends_the_transaction_is_refused(tmp_path: Path) -> None:
    rig = started(tmp_path)

    def commits(conn: sqlite3.Connection) -> str | None:
        conn.execute("COMMIT")
        return None

    assert rig.refused(check=commits).code is Code.CHECK
    assert rig.events() == []


def test_a_check_that_raises_sends_and_records_nothing(tmp_path: Path) -> None:
    rig = started(tmp_path)

    def broken(conn: sqlite3.Connection) -> str | None:
        raise RuntimeError("cannot count")

    with pytest.raises(RuntimeError):
        rig.send(check=broken)
    assert rig.requests == []
    assert rig.events() == []


def test_the_record_events_are_the_callers_only(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.journal.record("refused", ENTRY)
    for event in ("sending", "settled", "restore_ack", "prune", "clock", "head_repaired"):
        with pytest.raises(ValueError, match="not an event"):
            rig.journal.record(event, ENTRY)
    with pytest.raises(Refused):
        rig.journal.record("declined", ENTRY, attempt="x")
    assert rig.events() == ["refused"]


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE journal SET outcome = 'applied'",
        "DELETE FROM journal",
        "INSERT OR REPLACE INTO journal (id, time, attempt, event, prev, mac)"
        " VALUES (1, 0, 'a', 'refused', 'p', 'm')",
    ],
)
def test_the_table_refuses_a_change_of_a_row(tmp_path: Path, statement: str) -> None:
    rig = started(tmp_path)
    rig.send()
    conn = sqlite3.connect(tmp_path / "mcparr.db")
    try:
        with pytest.raises(sqlite3.IntegrityError, match="append-only"):
            conn.execute(statement)
    finally:
        conn.close()


# --- the chain ----------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("statement", "bad"),
    [
        ("UPDATE journal SET target = 'another' WHERE id = 3", 3),
        ("UPDATE journal SET time = time + 1 WHERE id = 2", 2),
        ("UPDATE journal SET client = x'00ff' WHERE id = 3", 3),
        ("UPDATE journal SET client = CAST(x'ff' AS TEXT) WHERE id = 3", 3),
        ("UPDATE journal SET prev = x'00' WHERE id = 3", 3),
        ("DELETE FROM journal WHERE id = 3", 4),
        ("DELETE FROM journal WHERE id = 1", 2),
        (
            "UPDATE journal SET id = CASE id WHEN 2 THEN 100 WHEN 3 THEN 2 ELSE id END"
            " WHERE id IN (2, 3); UPDATE journal SET id = 3 WHERE id = 100",
            2,
        ),
        (
            "INSERT INTO journal (time, attempt, event, prev, mac)"
            " VALUES (1, 'a', 'config', 'p', 'm')",
            7,
        ),
    ],
)
def test_verify_names_the_first_bad_row(tmp_path: Path, statement: str, bad: int) -> None:
    rig = started(tmp_path)
    for _ in range(3):
        rig.send(settle="applied")
    with hand_edit(tmp_path) as conn:
        conn.executescript(statement)
    report = verify(tmp_path)
    assert (report.problem, report.bad_row) == (Problem.BAD_ROW, bad)
    error = rig.refused()
    assert error.code is Code.BROKEN
    assert f"row {bad}" in str(error)
    assert rig.health.messages()[0].severity is Severity.ERROR
    with pytest.raises(Refused):
        rig.journal.acknowledge_restore("admin")


def test_other_rows_look_at_the_newest_row_only_and_a_change_at_all_of_them(
    tmp_path: Path,
) -> None:
    rig = started(tmp_path)
    for _ in range(3):
        rig.send(settle="applied")
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET plan = 'x' WHERE id = 2")
    rig.journal.record("refused", ENTRY)
    assert rig.refused().code is Code.BROKEN
    assert any("row in the record of changes" in m.message for m in rig.health.messages())
    # A later row that needs no whole walk does not say the journal is well again.
    rig.journal.record("refused", ENTRY)
    assert any("row in the record of changes" in m.message for m in rig.health.messages())


def test_no_row_is_appended_after_an_altered_newest_row(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET plan = 'x' WHERE id = 2")
    with pytest.raises(Refused) as caught:
        rig.journal.record("refused", ENTRY)
    assert caught.value.code is Code.BROKEN
    assert len(rig.journal.rows()) == 2


def test_a_head_is_not_repaired_over_a_broken_chain(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    old = (tmp_path / HEAD_FILE).read_bytes()
    rig.journal.record("refused", ENTRY)
    (tmp_path / HEAD_FILE).write_bytes(old)
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET plan = 'x' WHERE id = 1")
    with pytest.raises(Refused) as caught:
        rig.journal.record("refused", ENTRY)
    assert caught.value.code is Code.BROKEN
    assert (tmp_path / HEAD_FILE).read_bytes() == old


def test_a_cut_tail_passes_the_chain_and_is_found_by_the_head(tmp_path: Path) -> None:
    rig = started(tmp_path)
    for _ in range(3):
        rig.send(settle="applied")
    with hand_edit(tmp_path) as conn:
        conn.execute("DELETE FROM journal WHERE id > 4")
    assert verify(tmp_path).problem is Problem.HEAD_PAST
    assert rig.refused().code is Code.LOCKED


def test_a_database_and_key_replaced_together_are_not_seen(tmp_path: Path) -> None:
    """The stated limit: the whole directory put back looks untouched."""
    rig = started(tmp_path)
    rig.send(settle="applied")
    copy = {p.name: p.read_bytes() for p in tmp_path.iterdir() if not p.name.endswith("-shm")}
    rig.send(settle="applied")
    for path in tmp_path.iterdir():
        path.unlink()
    for name, content in copy.items():
        (tmp_path / name).write_bytes(content)
        (tmp_path / name).chmod(0o600)
    report = verify(tmp_path)
    assert report.problem is None
    assert report.rows == 2


# --- the key ------------------------------------------------------------------------------------


@pytest.mark.parametrize("fault", ["missing", "readable", "short"])
def test_rows_with_no_usable_key_refuse_and_make_no_new_one(tmp_path: Path, fault: str) -> None:
    rig = started(tmp_path)
    rig.send()
    key = tmp_path / KEY_FILE
    if fault == "missing":
        key.unlink()
    elif fault == "readable":
        key.chmod(0o644)
    else:
        key.write_bytes(b"short")
    before = key.read_bytes() if key.exists() else None
    assert rig.refused().code is Code.NO_KEY
    assert verify(tmp_path).problem is Problem.NO_KEY
    assert (key.read_bytes() if key.exists() else None) == before
    assert any("journal.key" in m.message for m in rig.health.messages())
    with pytest.raises(Refused):
        rig.journal.prune()
    assert rig.events() == ["sending"]


def test_a_key_with_no_rows_starts_the_chain(tmp_path: Path) -> None:
    (tmp_path / KEY_FILE).write_bytes(b"k" * 32)
    (tmp_path / KEY_FILE).chmod(0o600)
    rig = started(tmp_path)
    rig.send()
    assert (tmp_path / KEY_FILE).read_bytes() == b"k" * 32
    assert verify(tmp_path).problem is None


# --- the clock ----------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [0o644, 0o600])
def test_an_unusable_key_with_no_rows_is_not_written_over(tmp_path: Path, mode: int) -> None:
    (tmp_path / KEY_FILE).write_bytes(b"k" * (32 if mode == 0o644 else 5))
    (tmp_path / KEY_FILE).chmod(mode)
    before = (tmp_path / KEY_FILE).read_bytes()
    rig = started(tmp_path)
    assert rig.refused().code is Code.UNWRITABLE
    assert (tmp_path / KEY_FILE).read_bytes() == before
    assert rig.events() == []


def test_the_key_needs_no_hard_links(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("os.link", _no_space)
    rig = started(tmp_path)
    rig.send()
    assert verify(tmp_path).problem is None


def test_a_clock_behind_the_newest_row_refuses_and_is_recorded_once(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send()
    rig.wall.now -= 4  # within the slack
    rig.send()
    rig.wall.now -= 60
    assert rig.lease.acquire()
    for _ in range(3):
        assert rig.refused().code is Code.CLOCK
    assert rig.events() == ["sending", "sending", "clock"]
    assert any(m.key == module.HEALTH_CLOCK for m in rig.health.messages())
    # What happened is still recorded.
    assert rig.journal.settle(attempt, "applied")
    with pytest.raises(Refused) as caught:
        rig.journal.prune()
    assert caught.value.code is Code.CLOCK
    rig.wall.now += 120
    assert rig.lease.acquire()
    rig.send()
    assert verify(tmp_path).problem is None
    assert not any(m.key == module.HEALTH_CLOCK for m in rig.health.messages())


@pytest.mark.parametrize("value", [float("nan"), float("inf")])
def test_a_clock_that_is_no_time_refuses(tmp_path: Path, value: float) -> None:
    rig = started(tmp_path)
    journal = Journal(rig.db, process="server-a", wall=lambda: value)
    with pytest.raises(Refused) as caught:
        journal.append_sending(new_attempt(), ENTRY, rig.lease)
    assert caught.value.code in (Code.CLOCK, Code.LEASE)
    assert rig.events() == []


# --- when it cannot be written ------------------------------------------------------------------


def _full(*args: object, **kwargs: object) -> None:
    raise sqlite3.OperationalError("database or disk is full")


def _no_space(*args: object, **kwargs: object) -> None:
    raise OSError(28, "No space left on device")


def _unwritable(rig: Rig) -> bool:
    return any(m.key == module.HEALTH_JOURNAL for m in rig.health.messages())


def test_a_full_disk_at_sending_sends_nothing_until_an_append_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    rig.send()
    with monkeypatch.context() as patch:
        patch.setattr(Journal, "_insert", _full)
        error = rig.refused()
        assert str(error) == "not sent: MCParr cannot write its journal"
        assert _unwritable(rig)
        patch.setattr(module, "_write_temp", _no_space)
        rig.journal.check()  # a look that cannot write either does not say it works again
        assert _unwritable(rig)
    rig.send()
    assert not _unwritable(rig)
    assert rig.events() == ["sending", "sending"]


@pytest.mark.parametrize("point", ["key", "genesis head", "head"])
def test_a_disk_that_fails_at_any_point_of_sending_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, point: str
) -> None:
    rig = started(tmp_path)
    real = module._write_head
    calls: list[int] = []

    def head(data_dir: Path, value: module.Head) -> None:
        calls.append(value.id)
        if (value.id == 0) == (point == "genesis head"):
            _no_space()
        real(data_dir, value)

    with monkeypatch.context() as patch:
        if point == "key":
            patch.setattr(module, "_make_key", _no_space)
        else:
            patch.setattr(module, "_write_head", head)
        assert rig.refused().code is Code.UNWRITABLE
    # A row that was stored before the head failed is repaired and ended, never sent.
    rig.send()
    assert len(rig.requests) == 1
    assert verify(tmp_path).problem is None


def test_a_head_that_was_not_written_ends_the_unsent_row_as_failed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    real = module._write_head
    failed: list[int] = []

    def once(data_dir: Path, value: module.Head) -> None:
        if not failed:
            failed.append(value.id)
            _no_space()
        real(data_dir, value)

    monkeypatch.setattr(module, "_write_head", once)
    assert rig.refused().code is Code.UNWRITABLE
    assert rig.events() == ["sending", "settled", "sending", "head_repaired", "settled"]
    last = rig.journal.rows()[-1]
    assert last["outcome"] == "failed"
    assert str(last["detail"]).startswith("not sent")


def test_a_locked_database_is_a_refusal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = started(tmp_path)
    monkeypatch.setattr(database, "BUSY_TIMEOUT_MS", 50)
    other = sqlite3.connect(tmp_path / "mcparr.db", isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        assert rig.refused().code is Code.UNWRITABLE
    finally:
        other.close()
    assert _unwritable(rig)


def test_a_held_directory_lock_is_a_refusal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    monkeypatch.setattr(module, "LOCK_SECONDS", 0.05)
    with module._directory_lock(tmp_path):
        assert rig.refused().code is Code.UNWRITABLE


@pytest.mark.anyio
async def test_a_settle_that_cannot_be_written_is_kept_and_written_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    attempt = rig.send()
    waited: list[float] = []
    slept = anyio.Event()

    async def sleep(seconds: float) -> None:
        waited.append(seconds)
        if len(waited) > 1:
            slept.set()
            await anyio.sleep_forever()

    settler = Settler(rig.journal, monotonic=rig.mono, sleep=sleep)
    with pytest.raises(ValueError, match="not an outcome"):
        await settler.settle(attempt, "fine")
    with monkeypatch.context() as patch:
        patch.setattr(Journal, "_insert", _full)
        assert await settler.settle(attempt, "applied") is False
        rig.advance(300)
        await settler.retry()
        assert settler.pending == 1
        assert rig.events() == ["sending"]
    async with anyio.create_task_group() as group:
        group.start_soon(settler.run)
        await slept.wait()
        group.cancel_scope.cancel()
    assert waited[0] == 5.0
    assert settler.pending == 0
    assert rig.events() == ["sending", "settled"]
    assert len(rig.requests) == 1


@pytest.mark.anyio
async def test_a_settle_never_written_is_given_up_and_the_row_ends_unknown(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    attempt = rig.send()
    settler = Settler(rig.journal, monotonic=rig.mono)
    with monkeypatch.context() as patch:
        patch.setattr(Journal, "_insert", _full)
        assert await settler.settle(attempt, "applied") is False
        rig.advance(601)
        await settler.retry()
    assert settler.pending == 0
    assert rig.events() == ["sending"]
    later = Rig(tmp_path, name="server-b", wall=rig.wall)
    assert later.journal.recover() == 1
    assert later.journal.rows(attempt)[-1]["outcome"] == "unknown"


@pytest.mark.parametrize(
    ("free", "sent", "severity"),
    [
        (63 * 1024**2, False, Severity.ERROR),
        (64 * 1024**2, True, Severity.WARNING),
        (255 * 1024**2, True, Severity.WARNING),
        (256 * 1024**2, True, None),
    ],
)
def test_the_free_space_is_looked_at_before_sending(
    tmp_path: Path, free: int, sent: bool, severity: Severity | None
) -> None:
    rig = started(tmp_path)
    rig.free = free
    if sent:
        rig.send()
    else:
        assert rig.refused().code is Code.DISK
    found = [m.severity for m in rig.health.messages() if m.key == module.HEALTH_DISK]
    assert found == ([] if severity is None else [severity])


def test_free_space_that_cannot_be_read_refuses(tmp_path: Path) -> None:
    rig = started(tmp_path)
    journal = Journal(rig.db, process="server-a", wall=rig.wall, disk_free=_no_space)  # type: ignore[arg-type]
    with pytest.raises(Refused) as caught:
        journal.append_sending(new_attempt(), ENTRY, rig.lease)
    assert caught.value.code is Code.DISK


# --- text ---------------------------------------------------------------------------------------


def test_text_is_masked_and_a_held_value_is_withheld(tmp_path: Path) -> None:
    rig = started(tmp_path)
    entry = Entry(
        client="secret-name",
        tool="fake_set",
        target=f"a show {SECRET}",
        plan="x" * 9000,
        detail="why",
        address="192.0.2.7",
        declared=(),
    )
    attempt = rig.send(entry)
    row = rig.journal.rows(attempt)[0]
    assert row["client"] == "[REDACTED]"
    assert row["address"] == "192.0.2.7"
    assert row["target"] == WITHHELD
    assert row["detail"] == "why; held_value_removed"
    assert len(str(row["plan"])) <= 8000
    assert str(row["plan"]).endswith(" [cut]")
    assert SECRET not in repr(rig.journal.rows())


@pytest.mark.parametrize(
    "field", ["token_id", "tier", "address", "action_class", "fingerprint", "confirmed_by"]
)
def test_a_field_that_is_not_of_its_shape_is_withheld(tmp_path: Path, field: str) -> None:
    rig = started(tmp_path)
    attempt = rig.send(Entry(**{field: "two words and more"}, declared=()))  # type: ignore[arg-type]
    column = "class" if field == "action_class" else field
    assert rig.journal.rows(attempt)[0][column] == WITHHELD


def test_a_held_value_of_the_right_shape_is_withheld(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send(Entry(token_id=SECRET))
    row = rig.journal.rows(attempt)[0]
    assert (row["token_id"], row["detail"]) == (WITHHELD, "held_value_removed")


def test_a_held_value_is_looked_for_before_masking_too(tmp_path: Path) -> None:
    """A masker that hides a part of a held value would leave the rest to be stored."""
    rig = started(tmp_path)
    journal = Journal(
        rig.db,
        process="server-a",
        wall=rig.wall,
        mask=lambda text: text.replace("0000", "[number]"),
        holds=lambda text: SECRET in text,
    )
    attempt = new_attempt()
    journal.append_sending(attempt, Entry(target=f"a show {SECRET}", declared=()), rig.lease)
    assert journal.rows(attempt)[0]["target"] == WITHHELD


@pytest.mark.parametrize("reason", ["limit", "gate"])
def test_a_refusals_reason_stays_first_where_what_follows_it_is_held(
    tmp_path: Path, reason: str
) -> None:
    """The limits count a refusal by that reason: without it the row would count as a failure."""
    rig = started(tmp_path)
    journal = Journal(
        rig.db,
        process="server-a",
        wall=rig.wall,
        mask=str,
        holds=lambda text: "target" in text,
    )
    attempt = new_attempt()
    journal.record("refused", Entry(detail=f"{reason}; a pause for this target"), attempt=attempt)
    assert journal.rows(attempt)[0]["detail"] == f"{reason}; held_value_removed"


@pytest.mark.parametrize("masking", ["none", "raises"])
def test_text_that_cannot_be_masked_is_not_stored(tmp_path: Path, masking: str) -> None:
    rig = started(tmp_path)

    def broken(text: str) -> str:
        raise RuntimeError("masker")

    journal = Journal(
        rig.db,
        process="server-a",
        wall=rig.wall,
        mask=None if masking == "none" else broken,
        holds=None if masking == "none" else lambda text: False,
    )
    attempt = new_attempt()
    journal.append_sending(attempt, ENTRY, rig.lease)
    row = journal.rows(attempt)[0]
    assert row["target"] == row["plan"] == row["client"] == WITHHELD
    # MCParr's own words need no masking.
    journal.fence(attempt, rig.lease, 99)
    assert journal.rows(attempt)[-1]["detail"] == "lease lost before the request was sent"


# --- after a crash ------------------------------------------------------------------------------


def test_recovery_ends_an_open_change_of_a_gone_process_as_unknown(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send()
    other = Rig(tmp_path, name="server-b", wall=rig.wall)
    assert rig.journal.recover() == 0  # its own
    rig.advance(299)
    assert rig.lease.acquire()
    assert other.journal.recover() == 0  # the holder is alive
    rig.advance(100)
    assert other.journal.recover() == 1  # its lease ran out
    assert other.journal.recover() == 0
    last = other.journal.rows(attempt)[-1]
    assert (last["event"], last["outcome"]) == ("settled", "unknown")
    assert other.requests == []
    assert any("result is not known" in m.message for m in other.health.messages())


def test_recovery_leaves_a_young_row(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send()
    rig.lease.release()
    other = Rig(tmp_path, name="server-b", wall=rig.wall)
    rig.advance(299)
    assert other.journal.recover() == 0
    rig.advance(1)
    assert other.journal.recover() == 1


def test_recovery_waits_where_the_lease_row_cannot_be_read(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send()
    with sqlite3.connect(tmp_path / "mcparr.db") as conn:
        conn.execute("UPDATE writes_lease SET expires = 'x'")
    other = Rig(tmp_path, name="server-b", wall=rig.wall)
    rig.advance(1000)
    assert other.journal.recover() == 0


def test_an_unknown_change_is_reconciled_once(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send(settle="unknown")
    applied = rig.send(settle="applied")
    assert rig.journal.reconcile(applied, detail="matches") is False
    assert rig.journal.reconcile(new_attempt(), detail="matches") is False
    assert rig.journal.mark_reviewed(attempt) is True
    assert rig.journal.mark_reviewed(attempt) is False
    assert rig.journal.rows(attempt)[-1]["detail"] == "reviewed by the owner"


# --- age ----------------------------------------------------------------------------------------


def _aged(tmp_path: Path, old: int, new: int) -> Rig:
    rig = started(tmp_path)
    for _ in range(old):
        rig.send(settle="applied")
    rig.advance(100 * DAY)
    assert rig.lease.acquire()
    for _ in range(new):
        rig.send(settle="applied")
    return rig


def test_old_attempts_go_and_the_chain_still_checks_from_the_anchor(tmp_path: Path) -> None:
    rig = _aged(tmp_path, 1, 10)
    assert rig.journal.prune().removed == 2
    report = verify(tmp_path)
    assert (report.problem, report.rows, report.removed) == (None, 21, 2)
    assert rig.events()[-1] == "prune"
    rig.advance(100 * DAY)
    assert rig.lease.acquire()
    assert rig.journal.prune(allow_large=True).removed == 21
    report = verify(tmp_path)
    assert (report.problem, report.rows, report.removed) == (None, 1, 23)
    rig.send()
    assert verify(tmp_path).problem is None


@pytest.mark.parametrize(
    "statement",
    [
        "UPDATE journal_anchor SET count = 3",
        "UPDATE journal_anchor SET through_id = 1",
        "DELETE FROM journal_anchor",
        "DELETE FROM journal",
    ],
)
def test_an_altered_anchor_fails_the_check(tmp_path: Path, statement: str) -> None:
    rig = _aged(tmp_path, 1, 10)
    rig.journal.prune()
    with hand_edit(tmp_path) as conn:
        conn.execute(statement)
    assert verify(tmp_path).problem in (Problem.BAD_ANCHOR, Problem.BAD_ROW)


def test_an_attempt_is_never_split(tmp_path: Path) -> None:
    rig = started(tmp_path)
    first = new_attempt()
    epoch = rig.journal.append_sending(first, ENTRY, rig.lease)
    assert epoch == 1
    rig.send(settle="applied")
    rig.advance(100 * DAY)
    rig.journal.settle(first, "applied")  # the first attempt's newest row is young
    assert rig.journal.prune(allow_large=True).removed == 0
    assert len(rig.journal.rows()) == 4


def test_attempts_whose_rows_are_interleaved_are_not_split(tmp_path: Path) -> None:
    """The first attempt ends after the second began: with the second still young, the first
    cannot go without cutting the run in the middle of the second."""
    rig = started(tmp_path)
    first, second = new_attempt(), new_attempt()
    rig.journal.append_sending(first, ENTRY, rig.lease)
    rig.journal.append_sending(second, ENTRY, rig.lease)
    rig.journal.settle(first, "applied")
    rig.advance(100 * DAY)
    rig.journal.settle(second, "applied")
    assert rig.journal.prune().removed == 0
    assert len(rig.journal.rows()) == 4
    rig.advance(100 * DAY)
    assert rig.journal.prune().removed == 4


@pytest.mark.parametrize("state", ["open", "unknown"])
def test_an_unfinished_or_unreviewed_change_stays_with_all_after_it(
    tmp_path: Path, state: str
) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    kept = rig.send(settle="" if state == "open" else "unknown")
    rig.send(settle="applied")
    rig.advance(100 * DAY)
    assert rig.journal.prune(allow_large=True).removed == 2
    assert rig.journal.rows(kept)
    if state == "unknown":
        assert rig.journal.mark_reviewed(kept)
        rig.advance(100 * DAY)
        assert rig.journal.prune(allow_large=True).removed >= 5
        assert not rig.journal.rows(kept)


def _old_of(tmp_path: Path, old: int, total: int) -> Rig:
    """A journal of ``total`` rows of which the first ``old`` are old."""
    rig = started(tmp_path)
    for _ in range(old):
        rig.journal.record("refused", ENTRY)
    rig.advance(100 * DAY)
    assert rig.lease.acquire()
    for _ in range(total - old):
        rig.journal.record("refused", ENTRY)
    return rig


def test_a_large_removal_waits_for_the_owner(tmp_path: Path) -> None:
    rig = _old_of(tmp_path, 11, 100)
    result = rig.journal.prune()
    assert (result.removed, result.held) == (0, True)
    assert len(rig.journal.rows()) == 100
    assert any(m.key == module.HEALTH_PRUNE for m in rig.health.messages())
    assert rig.journal.prune(allow_large=True).removed == 11
    assert not any(m.key == module.HEALTH_PRUNE for m in rig.health.messages())


@pytest.mark.parametrize(("old", "total"), [(10, 100), (98, 99)])
def test_the_share_is_one_in_ten_and_counts_from_a_hundred_rows(
    tmp_path: Path, old: int, total: int
) -> None:
    rig = _old_of(tmp_path, old, total)
    assert rig.journal.prune().removed == old


def test_more_than_the_row_limit_waits_for_the_owner(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _aged(tmp_path, 1, 10)
    monkeypatch.setattr(module, "LARGE_PRUNE_ROWS", 1)  # also below a hundred rows
    assert rig.journal.prune().held


@pytest.mark.parametrize("days", [29, 3651])
def test_the_retention_has_bounds(tmp_path: Path, days: int) -> None:
    with pytest.raises(ValueError, match="retention"):
        Rig(tmp_path).journal.prune(days=days)


def test_a_broken_journal_is_not_pruned(tmp_path: Path) -> None:
    rig = _aged(tmp_path, 1, 10)
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET plan = 'x' WHERE id = 1")
    database.Database(tmp_path / "mcparr.db")
    with pytest.raises(Refused):
        rig.journal.prune()
    assert len(rig.journal.rows()) == 22


def test_a_prune_that_fails_removes_nothing_and_leaves_the_table_guarded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _aged(tmp_path, 1, 10)
    with monkeypatch.context() as patch:
        patch.setattr(Journal, "_insert", _full)
        with pytest.raises(Refused):
            rig.journal.prune()
    assert len(rig.journal.rows()) == 22
    assert verify(tmp_path).problem is None
    conn = sqlite3.connect(tmp_path / "mcparr.db")
    try:
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("DELETE FROM journal")
    finally:
        conn.close()


def test_the_databases_own_prune_leaves_the_journal(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send()
    rig.db.prune(activity_days=1, log_days=1, now=rig.wall.now + 1000 * DAY)
    assert rig.events() == ["sending"]


# --- text no database takes ---------------------------------------------------------------------

LONE = "a\ud800b"


def test_a_lone_surrogate_in_any_text_is_replaced(tmp_path: Path) -> None:
    rig = started(tmp_path)
    seen: list[str] = []

    def holds(text: str) -> bool:
        seen.append(text)
        return False

    journal = Journal(
        rig.db,
        process="server-a",
        wall=rig.wall,
        holds=holds,
        mask=lambda text: text + "\udc00",
    )
    attempt = new_attempt()
    entry = Entry(
        client=LONE, tool=LONE, instance=LONE, target=LONE, plan=LONE, detail=LONE,
        token_id=LONE, address="2001:db8::1%\ud800",
    declared=())  # fmt: skip
    journal.append_sending(attempt, entry, rig.lease)
    row = journal.rows(attempt)[0]
    assert row["target"] == row["plan"] == row["client"] == "a?b?"
    assert row["token_id"] == WITHHELD
    assert all(text.encode() for text in seen)
    assert journal.settle(attempt, "failed", detail=LONE)
    assert verify(tmp_path).problem is None


def test_a_holds_that_raises_withholds_a_shaped_field(tmp_path: Path) -> None:
    rig = started(tmp_path)

    def broken(text: str) -> bool:
        raise RuntimeError("holds")

    journal = Journal(rig.db, process="server-a", wall=rig.wall, holds=broken, mask=str)
    attempt = new_attempt()
    journal.append_sending(attempt, ENTRY, rig.lease)
    row = journal.rows(attempt)[0]
    assert row["token_id"] == row["address"] == row["fingerprint"] == row["target"] == WITHHELD


@pytest.mark.anyio
@pytest.mark.parametrize("error", [UnicodeEncodeError("utf-8", "x", 0, 1, "bad"), TypeError("x")])
async def test_one_row_that_cannot_be_written_does_not_end_the_retry_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    rig = started(tmp_path)
    bad, good = rig.send(), rig.send()
    real = rig.journal.settle

    def settle(attempt: str, outcome: str, **kwargs: object) -> bool:
        if attempt == bad:
            raise error
        return real(attempt, outcome, **kwargs)  # type: ignore[arg-type]

    settler = Settler(rig.journal, monotonic=rig.mono)
    with monkeypatch.context() as patch:
        patch.setattr(Journal, "_insert", _full)
        assert await settler.settle(good, "applied") is False
    monkeypatch.setattr(rig.journal, "settle", settle)
    assert await settler.settle(bad, "applied") is False
    await settler.retry()
    assert settler.pending == 1
    assert rig.journal.rows(good)[-1]["outcome"] == "applied"


# --- an outcome after unknown -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("outcome", "closed"), [("applied", True), ("failed", False), ("drift", False)]
)
def test_an_outcome_after_unknown_is_a_row_of_its_own(
    tmp_path: Path, outcome: str, closed: bool, caplog: pytest.LogCaptureFixture
) -> None:
    rig = started(tmp_path)
    attempt = rig.send(settle="unknown")
    assert rig.journal.settle(attempt, outcome, status=201, latency_ms=7)
    assert rig.journal.settle(attempt, outcome)  # there already
    assert rig.journal.settle(attempt, "unknown")
    assert not rig.journal.settle(attempt, "applied_unverified")  # one late outcome
    last = rig.journal.rows(attempt)[-1]
    assert (last["event"], last["outcome"], last["status"]) == ("reconciled", outcome, 201)
    assert len(rig.journal.rows(attempt)) == 3
    assert "after its change was ended unknown" in caplog.text
    rig.journal.recover()
    told = any(m.key == module.HEALTH_UNKNOWN for m in rig.health.messages())
    assert told is not closed
    rig.advance(100 * DAY)
    assert rig.journal.prune().removed == (3 if closed else 0)
    if not closed:
        assert rig.journal.mark_reviewed(attempt)


def test_an_outcome_after_a_review_is_still_recorded(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send(settle="unknown")
    assert rig.journal.mark_reviewed(attempt)
    assert rig.journal.settle(attempt, "failed")
    assert rig.journal.rows(attempt)[-1]["outcome"] == "failed"


def test_an_end_other_than_unknown_stays(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send(settle="failed")
    assert not rig.journal.settle(attempt, "applied")
    assert rig.journal.settle(attempt, "failed")
    assert len(rig.journal.rows(attempt)) == 2


@pytest.mark.anyio
async def test_the_settler_says_true_only_when_the_outcome_is_recorded(tmp_path: Path) -> None:
    rig = started(tmp_path)
    late = rig.send(settle="unknown")
    other = rig.send(settle="failed")
    settler = Settler(rig.journal)
    assert await settler.settle(late, "applied") is True
    assert await settler.settle(other, "applied") is False
    assert settler.pending == 0


# --- the question and the target ----------------------------------------------------------------


def test_a_question_is_recorded_under_the_attempt_that_is_then_sent(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = new_attempt()
    with pytest.raises(Refused):
        rig.journal.record("asked", ENTRY)
    rig.journal.record("asked", ENTRY, attempt=attempt)
    rig.journal.append_sending(attempt, ENTRY, rig.lease)
    with pytest.raises(Refused):
        rig.journal.append_sending(attempt, ENTRY, rig.lease)
    declined = new_attempt()
    rig.journal.record("asked", ENTRY, attempt=declined)
    rig.journal.record("declined", ENTRY, attempt=declined)
    with pytest.raises(Refused):
        rig.journal.append_sending(declined, ENTRY, rig.lease)
    assert rig.events() == ["asked", "sending", "asked", "declined"]


def test_a_question_with_no_answer_is_not_an_open_change(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.journal.record("asked", ENTRY, attempt=new_attempt())
    rig.advance(100 * DAY)
    other = Rig(tmp_path, name="server-b", wall=rig.wall)
    assert other.journal.recover() == 0
    assert other.journal.prune().removed == 1


REF = "0123456789abcdef" * 2


def test_the_target_reference_is_carried_and_sealed(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = rig.send(Entry(target_ref=REF), settle="unknown")
    assert rig.journal.settle(attempt, "applied")
    assert [r["target_ref"] for r in rig.journal.rows(attempt)] == [REF] * 3
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET target_ref = ? WHERE id = 1", ("f" * 32,))
    assert verify(tmp_path).bad_row == 1


@pytest.mark.parametrize("value", ["", "A" * 32, "a" * 31, "a" * 33, "g" * 32, "a" * 32 + "\n"])
def test_a_target_reference_that_is_not_one_refuses(tmp_path: Path, value: str) -> None:
    rig = started(tmp_path)
    assert rig.refused(Entry(target_ref=value)).code is Code.ENTRY
    with pytest.raises(Refused):
        rig.journal.record("asked", Entry(target_ref=value), attempt=new_attempt())
    assert rig.events() == []
    with sqlite3.connect(tmp_path / "mcparr.db") as conn, pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO journal (time, attempt, event, target_ref, prev, mac)"
            " VALUES (0, 'a', 'refused', ?, 'p', 'm')",
            (value,),
        )


@pytest.mark.parametrize("holds", ["held", "raises"])
def test_a_target_reference_that_is_held_or_cannot_be_looked_at_refuses(
    tmp_path: Path, holds: str
) -> None:
    rig = started(tmp_path)

    def look(text: str) -> bool:
        if holds == "raises":
            raise RuntimeError("holds")
        return text == REF

    journal = Journal(rig.db, process="server-a", wall=rig.wall, holds=look, mask=str)
    with pytest.raises(Refused) as caught:
        journal.append_sending(new_attempt(), Entry(target_ref=REF), rig.lease)
    assert caught.value.code is Code.ENTRY
    assert rig.events() == []


# --- who holds the write lock -------------------------------------------------------------------


def _write_elsewhere(path: Path) -> None:
    """Another writer of the database, one that does not wait: raises where the write lock is
    held."""
    conn = sqlite3.connect(path, timeout=0, isolation_level=None)
    try:
        conn.execute("BEGIN IMMEDIATE")
        conn.execute("INSERT OR REPLACE INTO meta (key, value) VALUES ('elsewhere', '1')")
        conn.execute("COMMIT")
    finally:
        conn.close()


@pytest.mark.parametrize("what", ["sending", "check", "prune", "acknowledge"])
def test_another_writer_gets_in_while_the_chain_is_walked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    rig = _old_of(tmp_path, 2, 100)
    if what == "acknowledge":
        (tmp_path / HEAD_FILE).unlink()
    real = module._sealed
    got_in: list[int] = []

    def sealed(key: bytes, row: dict[str, object]) -> bool:
        if row["id"] == 50:
            _write_elsewhere(tmp_path / "mcparr.db")
            got_in.append(50)
        return real(key, row)

    monkeypatch.setattr(module, "_sealed", sealed)
    if what == "sending":
        rig.send()
    elif what == "check":
        rig.journal.check()
    elif what == "prune":
        assert rig.journal.prune().removed == 2
    else:
        rig.journal.acknowledge_restore("admin")
    assert got_in


def test_another_writer_gets_in_while_recovery_looks_for_open_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    rig.send()
    real = module._rows
    got_in: list[bool] = []

    def rows(conn: sqlite3.Connection, where: str = "", *args: object) -> object:
        if "NOT IN" in where:
            _write_elsewhere(tmp_path / "mcparr.db")
            got_in.append(True)
        return real(conn, where, *args)

    monkeypatch.setattr(module, "_rows", rows)
    rig.journal.recover()
    assert got_in


@pytest.mark.parametrize("what", ["sending", "prune", "acknowledge", "repair"])
def test_a_newest_row_that_changed_after_the_walk_refuses(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    rig = _old_of(tmp_path, 2, 100)
    head = (tmp_path / HEAD_FILE).read_bytes()
    if what == "acknowledge":
        (tmp_path / HEAD_FILE).unlink()
    if what == "repair":
        rig.journal.record("refused", ENTRY)
        (tmp_path / HEAD_FILE).write_bytes(head)
    real = module._inspect

    def inspect(*args: object, **kwargs: object) -> object:
        found = real(*args, **kwargs)  # type: ignore[arg-type]
        with hand_edit(tmp_path) as conn:
            conn.execute("DELETE FROM journal WHERE id = (SELECT MAX(id) FROM journal)")
        return found

    def write() -> None:
        if what == "sending":
            rig.send()
        elif what == "prune":
            rig.journal.prune()
        elif what == "acknowledge":
            rig.journal.acknowledge_restore("admin")
        else:
            rig.journal.check()

    before = len(rig.journal.rows())
    monkeypatch.setattr(module, "_inspect", inspect)
    with pytest.raises(Refused, match="changed while checked"):
        write()
    assert rig.requests == []
    assert len(rig.journal.rows()) == before - 1


# --- what reaches the disk ----------------------------------------------------------------------


def test_the_head_and_its_directory_are_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    rig.send()
    synced: list[str] = []
    real = os.fsync

    def fsync(fd: int) -> None:
        info = os.fstat(fd)
        synced.append("directory" if stat.S_ISDIR(info.st_mode) else "file")
        real(fd)

    monkeypatch.setattr(os, "fsync", fsync)
    rig.journal.record("refused", ENTRY)
    assert synced == ["file", "directory"]


def test_the_journals_commit_is_synced(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = started(tmp_path)
    statements: list[str] = []
    real = sqlite3.connect

    def connect(*args: object, **kwargs: object) -> sqlite3.Connection:
        conn: sqlite3.Connection = real(*args, **kwargs)  # type: ignore[call-overload]
        conn.set_trace_callback(statements.append)
        return conn

    monkeypatch.setattr("sqlite3.connect", connect)
    rig.journal.record("refused", ENTRY)
    insert = next(i for i, s in enumerate(statements) if s.startswith("INSERT INTO journal"))
    begin = max(i for i, s in enumerate(statements[:insert]) if s.startswith("BEGIN"))
    assert statements[begin - 1] == "PRAGMA synchronous=FULL"


def test_another_writer_gets_in_while_prune_picks_what_to_remove(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = _old_of(tmp_path, 2, 100)
    real = module._removable
    got_in: list[bool] = []

    def removable(conn: sqlite3.Connection, cutoff: float) -> int | None:
        _write_elsewhere(tmp_path / "mcparr.db")
        got_in.append(True)
        return real(conn, cutoff)

    monkeypatch.setattr(module, "_removable", removable)
    assert rig.journal.prune().removed == 2
    assert got_in


# --- giving up, and the question of the lock ----------------------------------------------------


@pytest.mark.anyio
async def test_a_dropped_outcome_is_told_once_and_a_callback_that_raises_ends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig = started(tmp_path)
    first, second = rig.send(), rig.send()
    other = rig.send(settle="failed")
    done = rig.send()
    told: list[tuple[str, str]] = []

    def give_up(attempt: str, outcome: str) -> None:
        told.append((attempt, outcome))
        raise RuntimeError("unexpected")

    settler = Settler(rig.journal, monotonic=rig.mono, on_give_up=give_up)
    assert await settler.settle(done, "applied")
    assert not await settler.settle(other, "applied")
    assert told == [(other, "applied")]
    with monkeypatch.context() as patch:
        patch.setattr(Journal, "_insert", _full)
        assert not await settler.settle(first, "applied")
        assert not await settler.settle(second, "drift")
        assert len(told) == 1
        rig.advance(601)
        await settler.retry()
    assert told[1:] == [(first, "applied"), (second, "drift")]
    assert settler.pending == 0
    assert "was not told" in caplog.text


def test_a_sound_and_an_empty_journal_are_not_locked(tmp_path: Path) -> None:
    rig = started(tmp_path)
    assert rig.journal.locked() is None
    rig.send()
    rig.send()
    assert rig.journal.locked() is None
    (tmp_path / HEAD_FILE).write_text(json.dumps({"id": 1, "mac": rig.journal.rows()[0]["mac"]}))
    # One row past the head is what a crash leaves: repaired at the next append.
    assert rig.journal.locked() is None


def test_checking_and_asking_on_an_empty_data_folder_make_nothing(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    assert rig.journal.check().empty
    assert rig.journal.locked() is None
    after = sorted(path.name for path in tmp_path.iterdir())
    assert [name for name in after if not name.startswith("mcparr.db")] == []
    assert KEY_FILE not in after
    assert HEAD_FILE not in after
    assert set(_tables(tmp_path).values()) == {0}
    assert rig.health.messages() == []
    conn = sqlite3.connect(tmp_path / "mcparr.db")
    try:
        assert not conn.execute("SELECT 1 FROM meta WHERE key = 'journal_probe'").fetchone()
    finally:
        conn.close()


@pytest.mark.parametrize(
    ("damage", "code"),
    [
        ("no key", Code.NO_KEY),
        ("no head", Code.LOCKED),
        ("newest row", Code.BROKEN),
        ("clock", Code.CLOCK),
    ],
)
def test_the_question_of_the_lock_sees_without_a_walk(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: str, code: Code
) -> None:
    rig = started(tmp_path)
    rig.send()
    if damage == "no key":
        (tmp_path / KEY_FILE).unlink()
    elif damage == "no head":
        (tmp_path / HEAD_FILE).unlink()
    elif damage == "newest row":
        with hand_edit(tmp_path) as conn:
            conn.execute("UPDATE journal SET detail = 'x' WHERE id = 1")
    else:
        rig.wall.now -= 6
    walked: list[bool] = []
    real = module._walk

    def walk(conn: sqlite3.Connection | None, key: bytes | None, *, whole: bool = True) -> object:
        walked.append(whole)
        return real(conn, key, whole=whole)

    monkeypatch.setattr(module, "_walk", walk)
    found = rig.journal.locked()
    assert found is not None
    assert found.code is code
    assert walked == [False]


def test_an_unusable_key_beside_an_empty_journal_is_locked(tmp_path: Path) -> None:
    rig = started(tmp_path)
    (tmp_path / KEY_FILE).write_bytes(b"short")
    found = rig.journal.locked()
    assert found is not None
    assert found.code is Code.NO_KEY


def test_the_lock_question_remembers_what_a_walk_found_until_one_holds(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send()
    rig.send()
    with hand_edit(tmp_path) as conn:
        detail = conn.execute("SELECT detail FROM journal WHERE id = 1").fetchone()[0]
        conn.execute("UPDATE journal SET detail = 'x' WHERE id = 1")
    assert rig.journal.locked() is None  # below the newest row, and not walked yet
    rig.journal.check()
    rig.journal.record("start", Entry())  # an append that walks nothing forgets nothing
    found = rig.journal.locked()
    assert found is not None
    assert found.code is Code.BROKEN
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET detail = ? WHERE id = 1", (detail,))
    rig.journal.check()
    assert rig.journal.locked() is None


def test_a_journal_that_cannot_be_looked_at_is_not_called_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    rig.send()
    monkeypatch.setattr(module, "LOCK_SECONDS", 0.05)
    with module._directory_lock(tmp_path):
        found = rig.journal.locked()
    assert found is not None
    assert found.code is Code.UNWRITABLE


def test_a_database_that_cannot_be_read_is_not_called_open(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)

    def broken() -> object:
        raise database.DatabaseError("busy")

    monkeypatch.setattr(rig.db, "reading", broken)
    found = rig.journal.locked()
    assert found is not None
    assert found.code is Code.UNWRITABLE


# --- after the owner, after the walk ------------------------------------------------------------


def test_an_acknowledged_restore_is_no_longer_called_broken(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send()
    backup = tmp_path / "backup"
    with sqlite3.connect(tmp_path / "mcparr.db") as source, sqlite3.connect(backup) as target:
        source.backup(target)
    rig.send()
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET detail = 'x' WHERE id = 1")
    assert rig.journal.check().problem is Problem.BAD_ROW
    for name in ("mcparr.db-wal", "mcparr.db-shm"):
        (tmp_path / name).unlink(missing_ok=True)
    os.replace(backup, tmp_path / "mcparr.db")
    Database(tmp_path / "mcparr.db")  # back to WAL mode
    found = rig.journal.locked()
    assert found is not None
    assert found.code is Code.LOCKED
    rig.journal.acknowledge_restore("admin")
    assert rig.journal.locked() is None
    assert rig.lease.acquire()
    rig.send()


@pytest.mark.parametrize("walker", ["check", "prune", "sending", "nothing to acknowledge"])
def test_a_walk_that_holds_forgets_the_damage(tmp_path: Path, walker: str) -> None:
    rig = started(tmp_path)
    rig.send()
    rig.send()
    with hand_edit(tmp_path) as conn:
        detail = conn.execute("SELECT detail FROM journal WHERE id = 1").fetchone()[0]
        conn.execute("UPDATE journal SET detail = 'x' WHERE id = 1")
    rig.journal.check()
    assert rig.journal.locked() is not None
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET detail = ? WHERE id = 1", (detail,))
    if walker == "check":
        rig.journal.check()
    elif walker == "prune":
        rig.journal.prune()
    elif walker == "sending":
        rig.send()
    else:
        with pytest.raises(Refused, match="nothing to acknowledge"):
            rig.journal.acknowledge_restore("admin")
    assert rig.journal.locked() is None


@pytest.mark.anyio
async def test_a_pending_end_that_goes_while_another_is_written_is_passed_over(
    tmp_path: Path,
) -> None:
    rig = started(tmp_path)
    told: list[tuple[str, str]] = []
    settler = Settler(
        rig.journal, monotonic=rig.mono, on_give_up=lambda *dropped: told.append(dropped)
    )
    a, b = "a" * 32, "b" * 32

    def write_a() -> bool:
        settler._pending.pop(b)  # b's own write finished while a's ran
        rig.mono.now += 10_000  # and b's time is over
        return True

    settler._pending[a] = (write_a, "applied", rig.mono() + 600)
    settler._pending[b] = (lambda: True, "applied", rig.mono() + 600)
    await settler.retry()
    assert settler.pending == 0
    assert told == []


@pytest.mark.parametrize("what", ["sending", "prune", "acknowledge", "repair", "unreadable"])
def test_a_head_that_changed_after_the_walk_is_not_rewritten(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, what: str
) -> None:
    rig = _old_of(tmp_path, 2, 100)
    path = tmp_path / HEAD_FILE
    head = path.read_bytes()
    if what == "acknowledge":
        path.unlink()
    if what == "unreadable":
        path.write_bytes(b"nonsense")
    if what == "repair":
        rig.journal.record("refused", ENTRY)
        path.write_bytes(head)
    changed = json.dumps({"id": 1, "mac": "f" * 64}).encode()
    real = module._inspect

    def inspect(*args: object, **kwargs: object) -> object:
        found = real(*args, **kwargs)  # type: ignore[arg-type]
        path.write_bytes(changed)
        return found

    def write() -> None:
        if what == "sending":
            rig.send()
        elif what == "prune":
            rig.journal.prune()
        elif what == "repair":
            rig.journal.check()
        else:
            rig.journal.acknowledge_restore("admin")

    before = len(rig.journal.rows())
    monkeypatch.setattr(module, "_inspect", inspect)
    with pytest.raises(Refused) as refused:
        write()
    assert refused.value.code is Code.LOCKED
    assert rig.requests == []
    assert len(rig.journal.rows()) == before
    assert path.read_bytes() == changed


def test_an_unreadable_head_that_stays_is_acknowledged(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send()
    (tmp_path / HEAD_FILE).write_bytes(b"nonsense")
    rig.journal.acknowledge_restore("admin")
    assert rig.journal.locked() is None


@pytest.mark.parametrize("outcome", ["failed", "applied"])
def test_a_late_failure_after_the_review_is_logged_as_such(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, outcome: str
) -> None:
    rig = started(tmp_path)
    attempt = rig.send(settle="unknown")
    assert rig.journal.mark_reviewed(attempt)
    with caplog.at_level(logging.WARNING):
        assert rig.journal.settle(attempt, outcome)
    assert rig.journal.rows(attempt)[-1]["outcome"] == outcome
    told = [r for r in caplog.records if "closed as looked at" in r.getMessage()]
    assert [r.levelno for r in told] == ([logging.WARNING] if outcome == "failed" else [])
    assert all(attempt in r.getMessage() for r in told)


# --- what the owner is told ---------------------------------------------------------------------


def _health(rig: Rig, key: str) -> str:
    return next(m.message for m in rig.health.messages() if m.key == key)


@pytest.mark.parametrize(
    ("damage", "words", "action"),
    [
        ("no head", "journal.head is missing", "Put the file back"),
        ("bad head", "journal.head cannot be read", "Put the file back"),
        (
            "restored",
            "older than the record of changes, as after a restored",
            "confirm the restore",
        ),
        ("old head", "journal.head is older than the database", "confirm the restore"),
        ("other head", "does not belong to this database", "confirm the restore"),
        ("no key", "journal.key is missing", "Put the file back"),
        ("row", "altered or removed", "`mcparr journal verify`"),
    ],
)
def test_the_owner_is_told_what_happened_and_what_to_do(
    tmp_path: Path, damage: str, words: str, action: str
) -> None:
    rig = started(tmp_path)
    head = tmp_path / HEAD_FILE
    rig.send()
    first = head.read_bytes()
    rig.send()
    rig.send()
    if damage == "no head":
        head.unlink()
    elif damage == "bad head":
        head.write_bytes(b"nonsense")
    elif damage == "restored":
        head.write_text(json.dumps({"id": 9, "mac": "f" * 64}))
    elif damage == "old head":
        head.write_bytes(first)
    elif damage == "other head":
        head.write_text(json.dumps({"id": 3, "mac": "f" * 64}))
    elif damage == "no key":
        (tmp_path / KEY_FILE).unlink()
    else:
        with hand_edit(tmp_path) as conn:
            conn.execute("UPDATE journal SET detail = 'x' WHERE id = 2")
    rig.journal.check()
    told = _health(rig, module.HEALTH_LOCK)
    assert words in told
    assert action in told
    assert "Reading works as before, and changes are refused." in told
    assert not any(c.isdigit() for c in told)
    assert str(tmp_path) not in told


def test_the_other_messages_hold_no_number(tmp_path: Path) -> None:
    rig = _old_of(tmp_path, 2, 100)
    assert rig.lease.acquire()
    rig.send(settle="unknown")
    rig.journal.recover()
    for free in (200 * 1024**2, 1024**2):
        rig.free = free
        with contextlib.suppress(Refused):
            rig.send()
        assert "disk" in _health(rig, module.HEALTH_DISK)
    rig.free = 10 * 1024**3
    rig.wall.now -= 3600
    rig.refused()
    for _ in range(3):
        rig.journal.record("refused", ENTRY)
    messages = rig.health.messages()
    assert {module.HEALTH_CLOCK, module.HEALTH_UNKNOWN} <= {m.key for m in messages}
    assert not any(c.isdigit() for m in messages for c in m.message)


@pytest.mark.parametrize("how", ["SQLITE_FULL", "SQLITE_IOERR_SHMSIZE", "row", "head"])
def test_a_write_that_fails_for_want_of_room_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    rig = started(tmp_path)
    rig.send()

    def full(*args: object, **kwargs: object) -> None:
        error = sqlite3.OperationalError("fake")
        error.sqlite_errorname = how
        raise error

    with monkeypatch.context() as patch:
        if how == "head":
            patch.setattr(module, "_write_head", _no_space)
        else:
            patch.setattr(Journal, "_insert", _no_space if how == "row" else full)
        refused = rig.refused()
    assert refused.code is Code.UNWRITABLE
    assert "is full. Free some space, and MCParr then goes on by itself." in str(refused)
    told = _health(rig, module.HEALTH_JOURNAL)
    assert "is full" in told
    assert "Free some space, and MCParr then goes on by itself." in told
    rig.send()
    assert not any(m.key == module.HEALTH_JOURNAL for m in rig.health.messages())


def test_the_look_tells_of_a_full_disk_before_any_change_and_stops_when_there_is_room(
    tmp_path: Path,
) -> None:
    rig = Rig(tmp_path)
    rig.free = 1024**2
    rig.journal.check()
    assert "almost full" in _health(rig, module.HEALTH_DISK)
    assert not (tmp_path / KEY_FILE).exists()
    assert not (tmp_path / HEAD_FILE).exists()
    rig.free = 10 * 1024**3
    rig.journal.check()
    assert rig.health.messages() == []


# --- every message goes by the look that sets it ------------------------------------------------


def _up(rig: Rig, key: str) -> bool:
    return any(m.key == key for m in rig.health.messages())


def _look(rig: Rig, how: str) -> None:
    """One of the looks that is no send. A locked or a behind journal may refuse it."""
    with contextlib.suppress(Refused):
        if how == "check":
            rig.journal.check()
        elif how == "locked":
            rig.journal.locked()
        elif how == "prune":
            rig.journal.prune()
        elif how == "record":
            rig.journal.record("refused", ENTRY)
        else:
            rig.journal.recover()


def _head_gone(rig: Rig, patch: pytest.MonkeyPatch) -> Callable[[], None]:
    path = rig.data_dir / HEAD_FILE
    head = path.read_bytes()
    path.unlink()

    def put_back() -> None:
        path.write_bytes(head)

    return put_back


def _row_altered(rig: Rig, patch: pytest.MonkeyPatch) -> Callable[[], None]:
    with hand_edit(rig.data_dir) as conn:
        detail = conn.execute("SELECT detail FROM journal WHERE id = 1").fetchone()[0]
        conn.execute("UPDATE journal SET detail = 'x' WHERE id = 1")

    def mend() -> None:
        with hand_edit(rig.data_dir) as conn:
            conn.execute("UPDATE journal SET detail = ? WHERE id = 1", (detail,))

    return mend


def _clock_back(rig: Rig, patch: pytest.MonkeyPatch) -> Callable[[], None]:
    rig.wall.now -= 7200

    def forward() -> None:
        rig.wall.now += 7300

    return forward


def _no_room(rig: Rig, patch: pytest.MonkeyPatch) -> Callable[[], None]:
    patch.setattr(module, "_write_temp", _no_space)
    patch.setattr(Journal, "_insert", _full)
    return patch.undo


def _low_disk(rig: Rig, patch: pytest.MonkeyPatch) -> Callable[[], None]:
    rig.free = 1024**2

    def room() -> None:
        rig.free = 10 * 1024**3

    return room


def _unknown_change(rig: Rig, patch: pytest.MonkeyPatch) -> Callable[[], None]:
    attempt = rig.send(settle="unknown")

    def reviewed() -> None:
        assert rig.journal.mark_reviewed(attempt)

    return reviewed


@pytest.mark.parametrize(
    ("message", "cause", "sets", "clears"),
    [
        (module.HEALTH_LOCK, _head_gone, "check", "check"),
        (module.HEALTH_LOCK, _head_gone, "locked", "locked"),
        (module.HEALTH_LOCK, _head_gone, "record", "record"),
        (module.HEALTH_LOCK, _head_gone, "prune", "prune"),
        (module.HEALTH_LOCK, _row_altered, "check", "check"),
        (module.HEALTH_LOCK, _row_altered, "prune", "prune"),
        (module.HEALTH_CLOCK, _clock_back, "check", "check"),
        (module.HEALTH_CLOCK, _clock_back, "locked", "locked"),
        (module.HEALTH_CLOCK, _clock_back, "prune", "prune"),
        (module.HEALTH_CLOCK, _clock_back, "record", "record"),
        (module.HEALTH_JOURNAL, _no_room, "record", "check"),
        (module.HEALTH_JOURNAL, _no_room, "record", "record"),
        (module.HEALTH_DISK, _low_disk, "check", "check"),
        (module.HEALTH_UNKNOWN, _unknown_change, "recover", "recover"),
    ],
)
def test_a_message_is_cleared_without_a_send_by_the_look_that_sets_it(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    message: str,
    cause: Callable[[Rig, pytest.MonkeyPatch], Callable[[], None]],
    sets: str,
    clears: str,
) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    with monkeypatch.context() as patch:
        mend = cause(rig, patch)
        _look(rig, sets)
        assert _up(rig, message)
        _look(rig, clears)
        assert _up(rig, message)  # nothing changed yet
        mend()
        _look(rig, clears)
    assert not _up(rig, message)
    assert rig.requests == rig.requests[:2]


def test_the_message_of_a_removal_that_waits_goes_when_none_waits(tmp_path: Path) -> None:
    rig = _old_of(tmp_path, 100, 100)
    assert rig.journal.prune().held
    assert _up(rig, module.HEALTH_PRUNE)
    assert rig.journal.prune(days=3650).removed == 0
    assert not _up(rig, module.HEALTH_PRUNE)


def test_a_clock_a_few_seconds_behind_gives_no_message_anywhere(tmp_path: Path) -> None:
    rig = _old_of(tmp_path, 2, 100)
    rig.journal.record("refused", ENTRY)
    rig.wall.now -= 4
    for how in ("check", "locked", "prune", "record"):
        _look(rig, how)
        assert not _up(rig, module.HEALTH_CLOCK), how
    assert rig.lease.acquire()
    rig.send()
    assert rig.journal.locked() is None
    assert not _up(rig, module.HEALTH_CLOCK)


def test_an_edited_time_is_left_to_the_walk(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send()
    rig.send()
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET time = 'later' WHERE id = 1")
    assert rig.journal.check().problem is Problem.BAD_ROW


# --- a short wait is for its own call only ------------------------------------------------------


class LetGo:
    """The directory lock held on a descriptor of its own, as another thread holds it, and the
    journal's clock and sleep in its place: it is let go once the call waiting for it has asked
    for ``after`` seconds, so a call that gives up sooner is refused. No real time passes."""

    def __init__(self, data_dir: Path, patch: pytest.MonkeyPatch, after: float) -> None:
        self.now = 0.0
        self.after = after
        self.fd: int | None = os.open(data_dir, os.O_RDONLY)
        fcntl.flock(self.fd, fcntl.LOCK_EX)
        patch.setattr(module, "time", SimpleNamespace(monotonic=lambda: self.now, sleep=self.sleep))

    def sleep(self, seconds: float) -> None:
        self.now += seconds
        if self.now >= self.after:
            self.release()

    def release(self) -> None:
        if self.fd is not None:
            os.close(self.fd)
            self.fd = None


def _short_and_written(rig: Rig, patch: pytest.MonkeyPatch) -> None:
    assert rig.journal.record_change(lambda conn: Entry(plan="made up", declared=()), wait=0.2)


def _short_and_raised(rig: Rig, patch: pytest.MonkeyPatch) -> None:
    def decide(conn: sqlite3.Connection) -> Entry | None:
        raise RuntimeError("fake")

    with pytest.raises(RuntimeError):
        rig.journal.record_change(decide, wait=0.2)


def _short_and_refused(rig: Rig, patch: pytest.MonkeyPatch) -> None:
    with patch.context() as held:
        lock = LetGo(rig.data_dir, held, after=1.0)
        try:
            with pytest.raises(Refused):
                rig.journal.record_change(lambda conn: None, wait=0.2)
        finally:
            lock.release()


def _short_look(rig: Rig, patch: pytest.MonkeyPatch) -> None:
    assert rig.journal.locked(wait=0.1) is None


@pytest.mark.parametrize(
    "first", [_short_and_written, _short_and_raised, _short_and_refused, _short_look]
)
@pytest.mark.parametrize("then", ["record", "settle"])
def test_a_short_wait_is_not_kept_for_the_next_call_of_the_thread(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    first: Callable[[Rig, pytest.MonkeyPatch], None],
    then: str,
) -> None:
    rig = started(tmp_path)
    attempt = rig.send()
    first(rig, monkeypatch)
    lock = LetGo(tmp_path, monkeypatch, after=module.LOCK_SECONDS - 1)
    try:
        if then == "record":
            rig.journal.record("refused", Entry())
            assert rig.events()[-1] == "refused"
        else:
            assert rig.journal.settle(attempt, "applied")
            assert rig.events()[-1] == "settled"
    finally:
        lock.release()
    assert lock.now >= module.LOCK_SECONDS - 1


def test_a_refused_row_does_not_queue_behind_this_process_without_a_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = started(tmp_path)
    rig.send()
    monkeypatch.setattr(module, "LOCK_SECONDS", 0.05)
    found: list[BaseException] = []

    def refusing() -> None:
        try:
            rig.journal.record("refused", Entry())
        except Refused as error:
            found.append(error)

    waiting = threading.Thread(target=refusing, daemon=True)
    with rig.journal._lock:
        waiting.start()
        waiting.join(10)
        assert not waiting.is_alive(), "the row waits for the lock without a limit"
    [error] = found
    assert isinstance(error, Refused)
    assert str(error) == "not sent: the journal was busy, so preview again"
    assert "refused" not in rig.events()


@pytest.mark.parametrize("count", [25, 1])
def test_a_plan_that_does_not_fit_its_column_says_what_was_left_out(
    tmp_path: Path, count: int
) -> None:
    rig = started(tmp_path)
    items = tuple(f"Title {n:02d} " + "x" * (9000 if count == 1 else 500) for n in range(count))
    attempt = rig.send(
        Entry(tool="fake_set", plan="monitored: yes to no", items=items, declared=())
    )
    plan = str(rig.journal.rows(attempt)[0]["plan"])
    assert len(plan) <= 8000
    if count == 1:
        assert plan == "monitored: yes to no [cut: 1 more items]"
    else:
        kept = plan.count("Title ")
        assert items[0] in plan
        assert plan.endswith(f" [cut: {count - kept} more items]")


@pytest.mark.parametrize(
    "items", [(SECRET[:9], SECRET[9:]), ("a fake pass", "word 0000")], ids=["joined", "spaced"]
)
def test_a_held_value_split_over_two_items_is_withheld(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, items: tuple[str, str]
) -> None:
    """The journal looks for itself, whoever writes the row."""
    rig = started(tmp_path)
    held = (SECRET, "a fake pass word 0000")
    monkeypatch.setattr(rig.journal, "_holds", lambda text: any(one in text for one in held))
    attempt = rig.send(
        Entry(tool="fake_set", plan="monitored: yes to no", items=items, declared=())
    )
    row = rig.journal.rows(attempt)[0]
    assert row["plan"] == "[withheld]"
    assert row["detail"] == "held_value_removed"
