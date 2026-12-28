"""``mcparr journal verify``, what the server does with a journal at its start, and stdio."""

from __future__ import annotations

import contextlib
import fcntl
import logging
import os
import shutil
import sys
import tempfile
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp import Client, StdioServerParameters

from mcparr import cli
from mcparr.cli import main
from mcparr.health import Health
from mcparr.writes import journal as module
from mcparr.writes.journal import HEAD_FILE, KEY_FILE, Journal, new_attempt
from writes.journal_rig import ENTRY, Rig, files, hand_edit, started


def _verify(data_dir: Path) -> int:
    return main(["journal", "verify", "--data-dir", str(data_dir)], env={})


def test_verify_of_a_new_directory_creates_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert _verify(tmp_path) == 0
    assert "there is no journal" in capsys.readouterr().out
    assert list(tmp_path.iterdir()) == []


def test_verify_makes_no_data_directory(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    assert _verify(tmp_path / "absent") == 2
    assert "no data directory" in capsys.readouterr().err
    assert not (tmp_path / "absent").exists()


@pytest.mark.parametrize("open_elsewhere", [False, True])
def test_verify_reads_and_changes_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], open_elsewhere: bool
) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    held = rig.db.transaction() if open_elsewhere else contextlib.nullcontext()
    with held:
        before = files(tmp_path)
        assert _verify(tmp_path) == 0
        after = files(tmp_path)
    before.pop("mcparr.db-shm", None)
    after.pop("mcparr.db-shm", None)
    assert after == before
    assert "the journal checks out: 2 rows" in capsys.readouterr().out


def test_verify_sees_rows_still_in_the_write_ahead_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    import sqlite3

    rig = started(tmp_path)
    # An open reader keeps the write-ahead file from being folded in.
    reader = sqlite3.connect(tmp_path / "mcparr.db")
    try:
        reader.execute("SELECT COUNT(*) FROM meta").fetchone()
        rig.send(settle="applied")
        assert (tmp_path / "mcparr.db-wal").stat().st_size > 0
        assert _verify(tmp_path) == 0
    finally:
        reader.close()
    assert "2 rows" in capsys.readouterr().out


def _crashed(tmp_path: Path) -> Path:
    """A crash leaves the write-ahead file, and SQLite's shared file may be gone with it."""
    import sqlite3

    source, crashed = tmp_path / "running", tmp_path / "crashed"
    source.mkdir()
    crashed.mkdir()
    rig = started(source)
    reader = sqlite3.connect(source / "mcparr.db")
    try:
        reader.execute("SELECT COUNT(*) FROM meta").fetchone()
        rig.send(settle="applied")
        for name in ("mcparr.db", "mcparr.db-wal", KEY_FILE, HEAD_FILE):
            shutil.copy(source / name, crashed / name)
    finally:
        reader.close()
    return crashed


def _temp(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    temp = tmp_path / "temp"
    temp.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temp))
    return temp


def test_verify_after_a_crash_makes_no_side_file(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    crashed = _crashed(tmp_path)
    before = files(crashed)
    assert _verify(crashed) == 0
    assert files(crashed) == before
    assert "2 rows" in capsys.readouterr().out


def test_the_copy_is_private_and_removed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    crashed = _crashed(tmp_path)
    temp = _temp(tmp_path, monkeypatch)
    real = module._verify_at
    seen: dict[str, int] = {}

    def verify_at(path: Path, data_dir: Path, option: str) -> object:
        report = real(path, data_dir, option)
        seen["."] = path.parent.stat().st_mode & 0o777
        seen.update({found.name: found.stat().st_mode & 0o777 for found in path.parent.iterdir()})
        return report

    monkeypatch.setattr(module, "_verify_at", verify_at)
    mask = os.umask(0o022)
    try:
        assert _verify(crashed) == 0
    finally:
        os.umask(mask)
    assert seen.pop(".") == 0o700
    assert {"mcparr.db", "mcparr.db-wal"} <= set(seen)
    assert set(seen.values()) == {0o600}
    assert list(temp.iterdir()) == []


def test_verify_removes_only_the_copies_that_are_surely_its_own_and_left(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp = _temp(tmp_path, monkeypatch)
    data = tmp_path / "data"
    data.mkdir()

    def folder(name: str, *contents: str) -> Path:
        made = temp / name
        made.mkdir()
        for content in contents:
            (made / content).write_bytes(b"x")
        return made

    left = folder("mcparr-journal-verify-abcd1234", "mcparr.db", "mcparr.db-wal", "mcparr.db-shm")
    more = folder("mcparr-journal-verify-efgh5678", "mcparr.db", "notes")
    named = folder("mcparr-journal-verify-mine", "mcparr.db")
    used = folder("mcparr-journal-verify-inuse000", "mcparr.db")
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    (elsewhere / "mcparr.db").write_bytes(b"x")
    (temp / "mcparr-journal-verify-link0000").symlink_to(elsewhere)
    fd = os.open(used, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        assert _verify(data) == 0
    finally:
        os.close(fd)
    assert not left.exists()
    assert sorted(path.name for path in more.iterdir()) == ["mcparr.db", "notes"]
    assert (named / "mcparr.db").exists()
    assert (used / "mcparr.db").exists()
    assert (elsewhere / "mcparr.db").exists()


def test_verify_leaves_the_copy_of_another_user(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    temp = _temp(tmp_path, monkeypatch)
    theirs = temp / "mcparr-journal-verify-abcd1234"
    theirs.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    user = os.getuid()
    monkeypatch.setattr(os, "getuid", lambda: user + 1)
    assert _verify(data) == 0
    assert theirs.exists()


def test_verify_names_the_temporary_folder_it_cannot_use(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    crashed = _crashed(tmp_path)
    missing = tmp_path / "no-temp"
    monkeypatch.setattr(tempfile, "tempdir", str(missing))
    assert _verify(crashed) == 2
    assert f"temporary folder {missing}" in capsys.readouterr().err


def test_verify_names_the_bad_row(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rig = started(tmp_path)
    rig.send(settle="applied")
    with hand_edit(tmp_path) as conn:
        conn.execute("UPDATE journal SET plan = 'x' WHERE id = 2")
    assert _verify(tmp_path) == 1
    assert "row 2" in capsys.readouterr().err


def test_verify_says_the_journal_is_locked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = started(tmp_path)
    rig.send()
    (tmp_path / HEAD_FILE).unlink()
    assert _verify(tmp_path) == 1
    said = capsys.readouterr().err
    assert "the file journal.head is missing" in said
    assert "changes are refused" in said
    assert not (tmp_path / HEAD_FILE).exists()


def test_verify_of_a_directory_whose_database_was_removed_is_locked(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rig = started(tmp_path)
    rig.send()
    for path in tmp_path.glob("mcparr.db*"):
        path.unlink()
    assert _verify(tmp_path) == 1
    assert not (tmp_path / "mcparr.db").exists()


def test_verify_of_a_file_that_is_no_database(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "mcparr.db").write_bytes(b"not a database" * 100)
    assert _verify(tmp_path) == 2
    assert "database" in capsys.readouterr().err


@pytest.mark.parametrize(
    "arguments",
    [["journal"], ["journal", "prune"], ["journal", "verify", "extra"]],
)
def test_the_command_takes_verify_only(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], arguments: list[str]
) -> None:
    assert main([*arguments, "--data-dir", str(tmp_path / "new")], env={}) == 2
    assert "mcparr journal verify" in capsys.readouterr().err
    assert not (tmp_path / "new").exists()


def test_tending_leaves_a_directory_with_no_journal_alone(tmp_path: Path) -> None:
    rig = Rig(tmp_path)
    cli.tend_journal(rig.journal)
    assert not (tmp_path / KEY_FILE).exists()
    assert not (tmp_path / HEAD_FILE).exists()
    assert rig.journal.rows() == []


def test_tending_ends_open_changes_and_removes_old_ones(tmp_path: Path) -> None:
    rig = started(tmp_path)
    for _ in range(2):
        rig.send(settle="applied")
    rig.advance(100 * 86_400)
    assert rig.lease.acquire()
    for _ in range(100):
        rig.journal.record("refused", ENTRY)
    rig.send()
    rig.lease.release()
    rig.advance(301)
    server = Journal(rig.db, process="next", wall=rig.wall, health=Health())
    cli.tend_journal(server)
    assert server.rows()[-2]["outcome"] == "unknown"
    assert server.rows()[-1]["event"] == "prune"
    assert len(server.rows()) == 103


def test_tending_a_locked_journal_changes_nothing_and_says_so(tmp_path: Path) -> None:
    rig = started(tmp_path)
    rig.send()
    (tmp_path / HEAD_FILE).unlink()
    health = Health()
    cli.tend_journal(Journal(rig.db, process="next", wall=rig.wall, health=health))
    assert len(rig.journal.rows()) == 1
    assert [m.key for m in health.messages()] == ["writes:locked"]


def test_tending_that_fails_is_logged_and_tried_again(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    rig = started(tmp_path)
    rig.send()
    rig.wall.now -= 3600  # prune refuses on this clock
    with caplog.at_level(logging.WARNING):
        cli.tend_journal(rig.journal)
    assert "not tended" in caplog.text


def test_tending_never_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    rig = started(tmp_path)

    def broken() -> bool:
        raise TypeError("an edited row")

    monkeypatch.setattr(rig.journal, "exists", broken)
    cli.tend_journal(rig.journal)
    assert "not tended" in caplog.text


@pytest.mark.anyio
async def test_the_server_tends_the_journal_off_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import threading

    threads: list[int] = []

    def tend(journal: Journal) -> None:
        assert journal.data_dir == tmp_path
        threads.append(threading.get_ident())

    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 3:
            await anyio.Event().wait()

    monkeypatch.setattr(cli, "tend_journal", tend)
    rig = Rig(tmp_path)
    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            monkeypatch.setattr("mcparr.cli.anyio.sleep", sleep)
            group.start_soon(cli._tend_journal_forever, rig.journal)
            while len(pauses) < 3:
                await anyio.lowlevel.checkpoint()
            monkeypatch.undo()
            group.cancel_scope.cancel()
    assert pauses == [305.0, 3600.0, 3600.0]
    assert len(threads) == 3
    assert threading.get_ident() not in threads


@pytest.mark.anyio
@pytest.mark.parametrize("journal", ["none", "one row behind"])
async def test_stdio_never_writes_the_journal(tmp_path: Path, journal: str) -> None:
    assert main(["check", "--data-dir", str(tmp_path)], env={}) == 0
    if journal != "none":
        rig = started(tmp_path)
        rig.send()
        old = (tmp_path / HEAD_FILE).read_bytes()
        rig.journal.append_sending(new_attempt(), ENTRY, rig.lease)
        (tmp_path / HEAD_FILE).write_bytes(old)
    env = {k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "SYSTEMROOT"}}
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mcparr", "--stdio", "--data-dir", str(tmp_path)],
        env=env,
    )
    before: dict[str, Any] = {
        name: (tmp_path / name).read_bytes()
        for name in (KEY_FILE, HEAD_FILE)
        if (tmp_path / name).exists()
    }
    with anyio.fail_after(60):
        async with Client(params, mode="legacy") as client:
            await client.call_tool("stack_health", {})
    after = {
        name: (tmp_path / name).read_bytes()
        for name in (KEY_FILE, HEAD_FILE)
        if (tmp_path / name).exists()
    }
    assert after == before
    assert len(Rig(tmp_path).journal.rows()) == (0 if journal == "none" else 2)


def test_a_copy_being_read_is_not_taken_for_a_left_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crashed = _crashed(tmp_path)
    _temp(tmp_path, monkeypatch)
    real = module._verify_at
    kept: list[bool] = []

    def verify_at(path: Path, data_dir: Path, option: str) -> object:
        module._remove_left_copies()  # what a second verify does meanwhile
        kept.append(path.exists())
        return real(path, data_dir, option)

    monkeypatch.setattr(module, "_verify_at", verify_at)
    assert _verify(crashed) == 0
    assert kept == [True]


def test_a_copy_folder_removed_before_it_was_locked_is_made_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    crashed = _crashed(tmp_path)
    temp = _temp(tmp_path, monkeypatch)
    real = fcntl.flock
    removed: list[Path] = []

    def flock(fd: int, operation: int) -> None:
        found = list(temp.iterdir())
        if operation == fcntl.LOCK_EX and found and not removed:
            found[0].rmdir()  # a second verify took it for a left one
            removed.append(found[0])
        real(fd, operation)

    monkeypatch.setattr(fcntl, "flock", flock)
    assert _verify(crashed) == 0
    assert removed
    assert list(temp.iterdir()) == []


@pytest.mark.parametrize(("refused", "said"), [(0, "1 row\n"), (1, "2 rows\n")])
def test_verify_counts_one_row_as_one(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], refused: int, said: str
) -> None:
    rig = started(tmp_path)
    rig.send()
    for _ in range(refused):
        rig.journal.record("refused", ENTRY)
    assert _verify(tmp_path) == 0
    assert f"checks out: {said}" in capsys.readouterr().out
