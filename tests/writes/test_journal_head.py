"""The head file and the lock it puts on changes: one test for each thing that can be found."""

from __future__ import annotations

import json
import shutil
from pathlib import Path

import pytest

from mcparr.writes import journal as module
from mcparr.writes.journal import (
    HEAD_FILE,
    HEALTH_LOCK,
    Code,
    Problem,
    Refused,
    new_attempt,
    verify,
)
from writes.journal_rig import ENTRY, Rig, hand_edit, started


def _head(data_dir: Path) -> dict[str, object]:
    return dict(json.loads((data_dir / HEAD_FILE).read_text()))


def _two_changes(tmp_path: Path) -> Rig:
    rig = started(tmp_path)
    rig.send(settle="applied")
    rig.send(settle="applied")
    return rig


def _locked(rig: Rig, problem: Problem) -> None:
    """Every way to write is refused, and the head is left as it was found."""
    head = rig.data_dir / HEAD_FILE
    before = head.read_bytes() if head.exists() else None
    rows = len(rig.journal.rows())
    assert verify(rig.data_dir).problem is problem
    assert rig.journal.check().problem is problem
    error = rig.refused()
    assert error.code is Code.LOCKED
    assert str(error) == "writes are locked: the journal does not match its head file"
    with pytest.raises(Refused):
        rig.journal.record("config", ENTRY)
    with pytest.raises(Refused):
        rig.journal.prune()
    assert len(rig.journal.rows()) == rows
    assert (head.read_bytes() if head.exists() else None) == before
    assert any(m.key == HEALTH_LOCK for m in rig.health.messages())


def _unlocked_by_the_owner(rig: Rig) -> None:
    rig.journal.acknowledge_restore("admin")
    last = rig.journal.rows()[-1]
    assert (last["event"], last["client"]) == ("restore_ack", "admin")
    assert "the head was" in str(last["detail"])
    assert "the database ends at" in str(last["detail"])
    assert not any(m.key == HEALTH_LOCK for m in rig.health.messages())
    rig.send()
    assert verify(rig.data_dir).problem is None


def test_a_head_at_the_newest_row_changes_nothing(tmp_path: Path) -> None:
    rig = _two_changes(tmp_path)
    head = (tmp_path / HEAD_FILE).read_bytes()
    assert rig.journal.check().problem is None
    assert (tmp_path / HEAD_FILE).read_bytes() == head
    assert _head(tmp_path)["id"] == 4 == len(rig.journal.rows())


@pytest.mark.parametrize("committed", [1, 3], ids=["the first row ever", "a later row"])
def test_a_crash_between_commit_and_head_is_repaired(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, committed: int
) -> None:
    rig = started(tmp_path)
    real = module._write_head

    class Crash(BaseException):
        pass

    def write(data_dir: Path, head: module.Head) -> None:
        if head.id == committed:
            raise Crash
        real(data_dir, head)

    with monkeypatch.context() as patch:
        patch.setattr(module, "_write_head", write)

        def two_changes() -> None:
            rig.send(settle="applied")
            rig.send(settle="applied")

        with pytest.raises(Crash):
            two_changes()
    assert _head(tmp_path)["id"] == committed - 1
    assert verify(tmp_path).behind  # verify says so and writes nothing
    assert _head(tmp_path)["id"] == committed - 1
    assert rig.journal.check().problem is None
    assert rig.events()[-1] == "head_repaired"
    assert _head(tmp_path)["id"] == committed + 1
    assert not verify(tmp_path).behind


def test_two_rows_past_the_head_lock(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    old = (tmp_path / HEAD_FILE).read_bytes()
    rig.send(settle="applied")
    (tmp_path / HEAD_FILE).write_bytes(old)
    _locked(rig, Problem.HEAD_OLD)
    _unlocked_by_the_owner(rig)


def test_a_database_put_back_from_a_copy_locks(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    shutil.copy(tmp_path / "mcparr.db", tmp_path / "copy")
    for suffix in ("-wal",):
        assert not (tmp_path / f"mcparr.db{suffix}").exists()
    rig.send(settle="applied")
    shutil.copy(tmp_path / "copy", tmp_path / "mcparr.db")
    again = Rig(tmp_path, wall=rig.wall, mono=rig.mono)
    assert again.lease.acquire()
    _locked(again, Problem.HEAD_PAST)
    _unlocked_by_the_owner(again)


def test_a_database_from_before_the_first_change_locks(tmp_path: Path) -> None:
    Rig(tmp_path)
    shutil.copy(tmp_path / "mcparr.db", tmp_path / "copy")
    rig = started(tmp_path)
    rig.send(settle="applied")
    shutil.copy(tmp_path / "copy", tmp_path / "mcparr.db")
    again = Rig(tmp_path, wall=rig.wall, mono=rig.mono)
    assert again.lease.acquire()
    _locked(again, Problem.HEAD_PAST)
    _unlocked_by_the_owner(again)


def test_a_deleted_head_file_locks(tmp_path: Path) -> None:
    rig = _two_changes(tmp_path)
    (tmp_path / HEAD_FILE).unlink()
    _locked(rig, Problem.HEAD_MISSING)
    _unlocked_by_the_owner(rig)


def test_a_head_with_another_mac_locks(tmp_path: Path) -> None:
    rig = _two_changes(tmp_path)
    (tmp_path / HEAD_FILE).write_text(json.dumps({"id": 4, "mac": "f" * 64}))
    _locked(rig, Problem.HEAD_DIFFERS)
    _unlocked_by_the_owner(rig)


def test_a_head_one_behind_that_the_newest_row_does_not_follow_locks(tmp_path: Path) -> None:
    rig = _two_changes(tmp_path)
    (tmp_path / HEAD_FILE).write_text(json.dumps({"id": 3, "mac": "f" * 64}))
    _locked(rig, Problem.HEAD_DIFFERS)


@pytest.mark.parametrize(
    "content",
    [
        "",
        "not json",
        "[]",
        '{"id": 4}',
        '{"id": true, "mac": "' + "a" * 64 + '"}',
        '{"id": -1, "mac": "' + "a" * 64 + '"}',
        '{"id": 4, "mac": "short"}',
        '{"id": 4, "mac": 7}',
        "[" * 4000,
        "x" * 5000,
    ],
)
def test_a_head_file_that_cannot_be_read_locks(tmp_path: Path, content: str) -> None:
    rig = _two_changes(tmp_path)
    (tmp_path / HEAD_FILE).write_text(content)
    _locked(rig, Problem.HEAD_UNREADABLE)
    _unlocked_by_the_owner(rig)


def test_an_acknowledgement_needs_a_lock(tmp_path: Path) -> None:
    rig = _two_changes(tmp_path)
    with pytest.raises(Refused, match="nothing to acknowledge"):
        rig.journal.acknowledge_restore("admin")
    assert len(rig.journal.rows()) == 4


def test_an_acknowledgement_does_not_clear_a_broken_chain_behind_the_head(
    tmp_path: Path,
) -> None:
    rig = _two_changes(tmp_path)
    (tmp_path / HEAD_FILE).unlink()
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET plan = 'x' WHERE id = 2")
    with pytest.raises(Refused):
        rig.journal.acknowledge_restore("admin")
    assert not (tmp_path / HEAD_FILE).exists()


def test_an_acknowledgement_needs_the_key_even_of_an_empty_journal(tmp_path: Path) -> None:
    Rig(tmp_path)
    (tmp_path / HEAD_FILE).write_text(json.dumps({"id": 4, "mac": "f" * 64}))
    rig = Rig(tmp_path)
    with pytest.raises(Refused) as caught:
        rig.journal.acknowledge_restore("admin")
    assert caught.value.code is Code.NO_KEY
    assert rig.journal.rows() == []


def test_a_locked_journal_keeps_a_sent_change_open(tmp_path: Path) -> None:
    rig = started(tmp_path)
    attempt = new_attempt()
    rig.journal.append_sending(attempt, ENTRY, rig.lease)
    (tmp_path / HEAD_FILE).unlink()
    with pytest.raises(Refused):
        rig.journal.settle(attempt, "applied")
    assert not (tmp_path / HEAD_FILE).exists()
    assert rig.events() == ["sending"]
