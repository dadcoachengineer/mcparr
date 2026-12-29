"""What the server process does with the settings of changes."""

from __future__ import annotations

import logging
import socket
import sqlite3
import time
from pathlib import Path
from typing import Any

import anyio
import pytest
from fake_kinds import FAKE_SERVICE_KINDS

from mcparr import cli
from mcparr.applog import LOGGER_NAME
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.reload import Reloader
from mcparr.service import McpService
from mcparr.writes.actions.docker import RESTART_CONTAINER
from mcparr.writes.actions.qbittorrent import CHANGE_TAGS, SET_CATEGORY
from mcparr.writes.actions.seerr import DECLINE_REQUEST
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.journal import HEAD_FILE, KEY_FILE, Entry, Journal
from mcparr.writes.settings import resolve

pytestmark = pytest.mark.anyio


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as free:
        return int(free.getsockname()[1])


async def serve(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, first_poll: Any) -> None:
    stop = anyio.Event()

    async def run(self: Reloader) -> None:
        await first_poll(self)
        stop.set()

    monkeypatch.setattr(Reloader, "run", run)
    logger = logging.getLogger(LOGGER_NAME)
    previous = logger.level
    try:
        with anyio.fail_after(30):
            await cli.serve_http(tmp_path, kinds=FAKE_SERVICE_KINDS, env={}, stop=stop)
    finally:
        logger.setLevel(previous)


def config_text(more: str = "") -> str:
    return f"server: {{bind: 127.0.0.1, port: {free_port()}}}\n{more}"


def rows(tmp_path: Path) -> list[dict[str, object]]:
    return Journal(Database(tmp_path / "mcparr.db")).rows()


async def test_the_server_records_at_its_start_and_at_a_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config.yaml"
    text = config_text("writes: {enabled: true}\n")
    config.write_text(text)
    seen: list[int] = []

    async def first_poll(reloader: Reloader) -> None:
        seen.append(len(rows(tmp_path)))
        config.write_text(text.replace("enabled: true", "journal_retention_days: 30"))
        assert reloader.check()
        seen.append(len(rows(tmp_path)))

    await serve(tmp_path, monkeypatch, first_poll)
    assert seen == [1, 2]


async def test_a_start_records_nothing_of_a_file_that_has_moved_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another server on the data directory saves, and records, between this one's reading of the
    file and its first record: what this one read is not written down over that."""
    config = tmp_path / "config.yaml"
    text = config_text("writes: {enabled: true}\n")
    config.write_text(text)
    logged = cli.record_start

    def overtaken(*args: Any) -> Any:
        started = logged(*args)
        config.write_text(text.replace("enabled: true", "journal_retention_days: 30"))
        other = McpService(
            runtime=started[0],
            kinds=FAKE_SERVICE_KINDS,
            db=Database(tmp_path / "mcparr.db"),
            health=Health(),
            writes_enabled=True,
        )
        assert other.change_log is not None
        assert other.change_log.record(resolve({"journal_retention_days": 30}, ()))
        return started

    monkeypatch.setattr(cli, "record_start", overtaken)
    seen: list[list[object]] = []

    async def first_poll(reloader: Reloader) -> None:
        seen.append([row["plan"] for row in rows(tmp_path)])
        reloader.check()
        seen.append([row["plan"] for row in rows(tmp_path)])

    await serve(tmp_path, monkeypatch, first_poll)
    assert seen == [["writes.journal_retention_days: not set -> 30"]] * 2


JOURNAL_TABLES = ("journal", "journal_anchor", "writes_lease", "writes_snapshot")


def as_0_6_3_left_it(tmp_path: Path) -> None:
    """A database as 0.6.3 leaves it: without the tables of changes."""
    path = tmp_path / "mcparr.db"
    Database(path)
    conn = sqlite3.connect(path)
    for table in JOURNAL_TABLES:
        conn.execute(f"DROP TABLE IF EXISTS {table}")
    conn.commit()
    conn.close()


@pytest.mark.parametrize("upgraded", [False, True])
async def test_a_server_without_the_section_makes_no_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, upgraded: bool
) -> None:
    if upgraded:
        open_credential_file(tmp_path, create=True)
        as_0_6_3_left_it(tmp_path)
    config = tmp_path / "config.yaml"
    text = config_text()
    config.write_text(text)
    tended = anyio.Event()
    real = cli.tend_journal

    def tend(*args: Any, **kwargs: Any) -> None:
        real(*args, **kwargs)
        anyio.from_thread.run_sync(tended.set)

    monkeypatch.setattr(cli, "tend_journal", tend)

    async def first_poll(reloader: Reloader) -> None:
        await tended.wait()
        config.write_text(text + "tools: {default: disabled}\n")
        assert reloader.check()

    await serve(tmp_path, monkeypatch, first_poll)
    db = Database(tmp_path / "mcparr.db")
    assert Journal(db).rows() == []
    assert db.writes_snapshot() is None
    assert not (tmp_path / HEAD_FILE).exists()
    assert not (tmp_path / KEY_FILE).exists()


async def test_the_server_watches_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    watched: list[McpService] = []

    async def watch(service: McpService) -> None:
        watched.append(service)

    async def first_poll(reloader: Reloader) -> None:
        await anyio.sleep(0.05)

    monkeypatch.setattr(cli, "_watch_journal_forever", watch)
    (tmp_path / "config.yaml").write_text(config_text(), encoding="utf-8")
    await serve(tmp_path, monkeypatch, first_poll)
    assert len(watched) == 1


async def test_the_record_and_the_tending_use_the_one_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(config_text("writes: {enabled: true}\n"))
    seen: list[object] = []
    real = McpService

    def built(**kwargs: Any) -> Any:
        service = real(**kwargs)
        assert service.change_log is not None
        seen.extend([service.journal, service.change_log._journal])
        return service

    async def tend(journal: Journal, runtime: object = None) -> None:
        seen.append(journal)

    async def first_poll(reloader: Reloader) -> None:
        await anyio.sleep(0.05)

    monkeypatch.setattr(cli, "McpService", built)
    monkeypatch.setattr(cli, "_tend_journal_forever", tend)
    await serve(tmp_path, monkeypatch, first_poll)
    assert len(seen) == 3
    assert seen[0] is seen[1] is seen[2]


async def test_the_interface_of_a_server_is_given_the_record_and_the_actions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "config.yaml").write_text(config_text())
    seen: list[tuple[object, object, object]] = []
    real = cli.web_state

    def made(service: McpService, *args: Any) -> Any:
        state = real(service, *args)
        seen.append((state.changes, service.change_log, state.actions))
        return state

    async def first_poll(reloader: Reloader) -> None:
        pass

    monkeypatch.setattr(cli, "web_state", made)
    await serve(tmp_path, monkeypatch, first_poll)
    ((given, own, actions),) = seen
    assert given is own is not None
    assert actions == {
        "sonarr_set_monitored": SET_MONITORED,
        "qbittorrent_set_category": SET_CATEGORY,
        "qbittorrent_change_tags": CHANGE_TAGS,
        "docker_restart_container": RESTART_CONTAINER,
        "seerr_decline_request": DECLINE_REQUEST,
    }


async def test_the_server_tries_a_record_again_and_tells_the_clients(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    told: list[str] = []
    answers = [False, True]

    class Changes:
        pending = True

        def retry(self) -> bool:
            told.append("retry")
            found = answers.pop(0)
            Changes.pending = not found
            return found

    class Service:
        change_log = Changes()

        async def notify_tools_changed(self) -> None:
            told.append("told")

    pauses: list[float] = []

    async def sleep(seconds: float) -> None:
        pauses.append(seconds)
        if len(pauses) == 4:
            raise _Done

    class _Done(Exception):
        pass

    monkeypatch.setattr("mcparr.cli.anyio.sleep", sleep)
    with pytest.raises(_Done):
        await cli._retry_changes_forever(Service())  # type: ignore[arg-type]
    assert told == ["retry", "retry", "told"]
    assert pauses == [cli.CHANGE_RETRY_SECONDS] * 4


async def test_the_journal_is_tended_with_the_days_that_are_set(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    days: list[object] = []

    def tend(journal: object, kept: int = 90, *, changes_on: bool = False) -> None:
        days.append(kept)

    class _Done(Exception):
        pass

    async def sleep(seconds: float) -> None:
        raise _Done

    class _Runtime:
        class writes:
            journal_retention_days = 31
            enabled = False

    monkeypatch.setattr(cli, "tend_journal", tend)
    monkeypatch.setattr("mcparr.cli.anyio.sleep", sleep)
    with pytest.raises(_Done):
        await cli._tend_journal_forever(object(), lambda: _Runtime())  # type: ignore[arg-type, return-value]
    assert days == [31]


async def test_the_retry_goes_on_after_what_it_does_not_expect(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    told: list[str] = []
    answers: list[object] = [RuntimeError("fake"), RuntimeError("fake"), True]

    class Changes:
        pending = True

        def retry(self) -> bool:
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            Changes.pending = False
            return True

    class Service:
        change_log = Changes()

        async def notify_tools_changed(self) -> None:
            told.append("told")

    class _Done(Exception):
        pass

    pauses: list[None] = []

    async def sleep(seconds: float) -> None:
        pauses.append(None)
        if len(pauses) == 5:
            raise _Done

    monkeypatch.setattr("mcparr.cli.anyio.sleep", sleep)
    with pytest.raises(_Done):
        await cli._retry_changes_forever(Service())  # type: ignore[arg-type]
    assert told == ["told"]
    assert [r.getMessage() for r in caplog.records] == ["the change settings were not tried again"]


@pytest.mark.parametrize(("days", "kept"), [(30, False), (200, True)])
async def test_the_journal_is_tended_with_the_retention_that_is_set(
    tmp_path: Path, days: int, kept: bool
) -> None:
    db = Database(tmp_path / "mcparr.db")
    now = time.time()
    # Older than the shortest retention and younger than the default, and then older than the
    # default and younger than the longest.
    age = 60 if days == 30 else 120
    old = Journal(db, wall=lambda: now - age * 86_400)
    for _ in range(3):
        old.record("refused", Entry())
    Journal(db).record("refused", Entry())
    cli.tend_journal(Journal(db), days)
    found = [r for r in Journal(db).rows() if isinstance(r["time"], float) and r["time"] < now - 1]
    assert bool(found) is kept
