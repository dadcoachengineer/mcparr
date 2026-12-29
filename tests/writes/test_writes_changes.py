"""The settings of changes in a running server: what is listed, and what the journal holds."""

from __future__ import annotations

import contextlib
import errno
import fcntl
import itertools
import json
import logging
import os
import sqlite3
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client
from test_service import ARR, FAKE_KEY, Setup, make_setup

from mcparr import cli
from mcparr import reload as reload_module
from mcparr.cli import tool_names
from mcparr.db import DatabaseError
from mcparr.health import Health
from mcparr.masking_audit import MaskingLog
from mcparr.reload import Reloader
from mcparr.runtime import Runtime, load_runtime
from mcparr.safety.redact import HeldSecrets
from mcparr.service import WRITES_HEALTH_KEY, McpService
from mcparr.writes import changes
from mcparr.writes import changes as changes_module
from mcparr.writes import journal as journal_module
from mcparr.writes import settings as write_settings
from mcparr.writes.changes import HEALTH_UNRECORDED, ChangeLog
from mcparr.writes.classes import ActionClass, Confirmer, Tier
from mcparr.writes.journal import (
    HEAD_FILE,
    HEALTH_JOURNAL,
    KEY_FILE,
    Entry,
    Journal,
    Refused,
    new_attempt,
)
from mcparr.writes.lease import Lease
from mcparr.writes.preview import LOCKED
from mcparr.writes.settings import Policy
from writes.action_fixtures import action, register
from writes.lock_waits import LockWaits
from writes.test_tier_http import LOCAL, Server, ask, listed, message, names

pytestmark = pytest.mark.anyio

SWITCHES: dict[str, Any] = {
    "enabled": True,
    "instances": {ARR["name"]: {"local": True, "actions": {LOCAL: True}}},
}


def config(writes: object = None, **more: Any) -> dict[str, Any]:
    document: dict[str, Any] = {
        "instances": [ARR],
        "server": {"http_transport": {"enabled": True}},
        **more,
    }
    if writes is not None:
        document["writes"] = writes
    return document


@pytest.fixture(autouse=True)
def fixture_action(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, action())


def log_of(service: McpService) -> ChangeLog:
    assert service.change_log is not None
    return service.change_log


def rows(data_dir: Path, setup: Setup) -> list[dict[str, object]]:
    return Journal(setup.db).rows()


def no_journal(data_dir: Path, setup: Setup) -> bool:
    return (
        not (data_dir / KEY_FILE).exists()
        and not (data_dir / HEAD_FILE).exists()
        and rows(data_dir, setup) == []
        and setup.db.writes_snapshot() is None
    )


async def offered(server: Server, who: str = "destructive") -> list[str]:
    async with server.app.lifespan():
        return names(await listed(server, who))


def started(tmp_path: Path, writes: object) -> Server:
    server = Server(tmp_path, config(writes))
    log_of(server.service).record(server.service.runtime.writes)
    return server


def reload(server: Server, writes: object) -> Runtime:
    server.setup.write(config(writes))
    return server.setup.load()


# --- what is offered ----------------------------------------------------------------------------


async def test_a_switched_on_action_is_listed_to_a_tier_that_reaches_it(tmp_path: Path) -> None:
    server = started(tmp_path, SWITCHES)
    async with server.app.lifespan():
        assert LOCAL in names(await listed(server, Tier.LOCAL.value))
        assert LOCAL not in names(await listed(server, Tier.READ.value))


async def test_new_tools_on_switches_no_action_on(tmp_path: Path) -> None:
    server = Server(tmp_path, config(tools={"default": "enabled"}))
    log_of(server.service).record(server.service.runtime.writes)
    assert LOCAL not in await offered(server)


async def test_no_action_is_on_before_its_settings_are_in_the_journal(tmp_path: Path) -> None:
    server = Server(tmp_path, config(SWITCHES))
    assert server.service.action_instances(action()) == []
    log_of(server.service).record(server.service.runtime.writes)
    assert server.service.action_instances(action()) == [ARR["name"]]


async def test_a_switch_turned_off_counts_for_the_next_call(tmp_path: Path) -> None:
    server = started(tmp_path, SWITCHES)
    spec = action()
    assert server.service.action_instances(spec) == [ARR["name"]]
    off = reload(server, {**SWITCHES, "enabled": False})
    server.service.use(off)
    # Already off, before the change is recorded.
    assert server.service.action_instances(spec) == []
    log_of(server.service).record(off.writes)
    assert server.service.action_instances(spec) == []
    assert LOCAL not in await offered(server)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_stdio_lists_no_action_with_everything_on(tmp_path: Path, mode: str) -> None:
    plain = make_setup(tmp_path, config())
    async with Client(plain.service.server, mode=mode) as c:
        before = (await c.list_tools()).model_dump_json()
    (tmp_path / "b").mkdir()
    setup = make_setup(tmp_path / "b", config(SWITCHES))
    assert setup.service.change_log is None
    assert setup.service.action_instances(action()) == []
    async with Client(setup.service.server, mode=mode) as c:
        assert (await c.list_tools()).model_dump_json() == before


# --- the record ---------------------------------------------------------------------------------


async def test_an_installation_without_the_section_makes_no_journal(tmp_path: Path) -> None:
    server = started(tmp_path, None)
    assert log_of(server.service).holds(server.service.runtime.writes)
    assert no_journal(tmp_path, server.setup)


@pytest.mark.parametrize("writes", [{}, {"enabled": False}, {"limits": {}}])
async def test_a_section_at_its_defaults_makes_no_journal(tmp_path: Path, writes: object) -> None:
    server = started(tmp_path, writes)
    assert no_journal(tmp_path, server.setup)


async def test_a_change_by_hand_is_recorded_once_over_restarts(tmp_path: Path) -> None:
    server = started(tmp_path, SWITCHES)
    (row,) = rows(tmp_path, server.setup)
    assert row["event"] == "config"
    assert row["detail"] == "source: file"
    assert row["client"] is None
    target = server.service.runtime.writes.targets["main"]
    assert row["plan"] == (
        "writes.enabled: not set -> on; "
        f"writes.instance_is.main: not set -> {target}; "
        f"writes.instances.main.actions.{LOCAL}: not set -> on; "
        "writes.instances.main.local: not set -> on"
    )
    log_of(server.service).record(server.service.runtime.writes)
    for _ in range(2):
        again = ChangeLog(server.setup.db, Journal(server.setup.db), Health())
        assert again.record(server.service.runtime.writes)
        assert again.holds(server.service.runtime.writes)
    assert len(rows(tmp_path, server.setup)) == 1


async def test_removing_the_section_is_recorded_with_what_was(tmp_path: Path) -> None:
    server = started(tmp_path, SWITCHES)
    log_of(server.service).record(reload(server, None).writes)
    assert "writes.enabled: on -> not set" in str(rows(tmp_path, server.setup)[-1]["plan"])


async def test_a_large_change_is_recorded_whole_in_several_rows(tmp_path: Path) -> None:
    actions = {f"fakearr_action_number_{n:03}": True for n in range(150)}
    writes = {"enabled": True, "instances": {"main": {"local": True, "actions": actions}}}
    server = started(tmp_path, writes)
    found = rows(tmp_path, server.setup)
    assert len(found) > 1
    text = "; ".join(str(row["plan"]) for row in found)
    assert all(f"{name}: not set -> on" in text for name in actions)
    assert log_of(server.service).holds(server.service.runtime.writes)
    ChangeLog(server.setup.db, Journal(server.setup.db), Health()).record(
        server.service.runtime.writes
    )
    assert len(rows(tmp_path, server.setup)) == len(found)


async def test_a_held_value_is_not_written_into_the_journal(tmp_path: Path) -> None:
    server = started(tmp_path, {**SWITCHES, "person_clients": [FAKE_KEY]})
    assert FAKE_KEY not in json.dumps(rows(tmp_path, server.setup))


async def test_a_value_that_cannot_be_read_is_health_with_a_count_only(tmp_path: Path) -> None:
    server = started(tmp_path, {**SWITCHES, "secret_looking_key": 1})
    server.service.use(server.service.runtime)
    (message,) = [m for m in server.setup.health.messages() if m.key == WRITES_HEALTH_KEY]
    assert message.message.startswith("1 setting under writes")
    assert "secret_looking_key" not in message.message
    server.service.use(reload(server, SWITCHES))
    assert not [m for m in server.setup.health.messages() if m.key == WRITES_HEALTH_KEY]


# --- a journal that cannot be written -----------------------------------------------------------


async def test_where_the_journal_cannot_be_written_no_action_is_offered(tmp_path: Path) -> None:
    server = started(tmp_path, {"enabled": True})
    (tmp_path / HEAD_FILE).unlink()  # the journal is locked
    on = reload(server, SWITCHES)
    server.service.use(on)
    log = log_of(server.service)
    assert not log.record(on.writes)
    assert log.pending
    assert server.service.action_instances(action()) == []
    assert [m for m in server.setup.health.messages() if m.key == HEALTH_UNRECORDED]
    assert not log.retry()
    assert len(rows(tmp_path, server.setup)) == 1
    Journal(server.setup.db, health=server.setup.health).acknowledge_restore("admin")
    assert log.retry()
    assert not log.pending
    assert server.service.action_instances(action()) == [ARR["name"]]
    assert not [m for m in server.setup.health.messages() if m.key == HEALTH_UNRECORDED]


async def test_a_file_that_changed_since_it_was_read_is_not_recorded(tmp_path: Path) -> None:
    server = Server(tmp_path, config(SWITCHES))
    log = log_of(server.service)
    assert not log.record(server.service.runtime.writes, current=lambda: False)
    assert rows(tmp_path, server.setup) == []
    assert server.service.action_instances(action()) == []


# --- the reload of a server ---------------------------------------------------------------------


async def test_a_reload_records_the_change_before_it_is_served(tmp_path: Path) -> None:
    server = Server(tmp_path, config())
    served: list[list[str]] = []

    def use(runtime: Runtime) -> None:
        server.service.use(runtime)
        served.append(server.service.action_instances(action()))

    audit = cli.logged_reload(MaskingLog(server.setup.db, {}), server.service.change_log)
    reloader = Reloader(
        server.service.runtime, server.setup.load, use, server.setup.health, audit=audit
    )
    server.setup.write(config(SWITCHES))
    assert reloader.check()
    assert served == [[ARR["name"]]]
    server.setup.write(config({**SWITCHES, "enabled": False}))
    assert reloader.check()
    assert served[-1] == []
    assert len(rows(tmp_path, server.setup)) == 2


def load_with_actions(data_dir: Path) -> Runtime:
    return load_runtime(
        data_dir,
        kinds={k: v.schema for k, v in FAKE_SERVICE_KINDS.items()},
        tools=tool_names(FAKE_SERVICE_KINDS),
        env={"ARR_KEY": FAKE_KEY},
        actions={a.name: a for a in (action(cls=ActionClass.DESTRUCTIVE),)},
    )


async def test_a_weaker_destructive_confirmer_loads_with_a_person_confirming(
    tmp_path: Path,
) -> None:
    server = Server(tmp_path, config(SWITCHES))
    server.setup.write(config({**SWITCHES, "confirmers": {LOCAL: "model"}}))
    writes = load_with_actions(tmp_path).writes
    assert writes.enabled
    assert writes.confirmer(action(cls=ActionClass.DESTRUCTIVE)) is Confirmer.PERSON
    assert [problem.startswith(f"writes.confirmers.{LOCAL}: ") for problem in writes.problems] == [
        True
    ]


async def test_a_process_loads_with_a_weaker_destructive_confirmer(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch, action(cls=ActionClass.DESTRUCTIVE))
    monkeypatch.setenv("ARR_KEY", FAKE_KEY)
    make_setup(tmp_path, config({"confirmers": {LOCAL: "model"}}))
    loaded = cli._load(tmp_path, FAKE_SERVICE_KINDS, {"ARR_KEY": FAKE_KEY})
    assert str(loaded).count("a person confirms this action") >= 1


async def test_one_and_true_are_different_settings(tmp_path: Path) -> None:
    server = started(tmp_path, {"limits": {"bulk_max": 1}})
    changed = reload(server, {"limits": {"bulk_max": True}})
    assert not log_of(server.service).holds(changed.writes)
    log_of(server.service).record(changed.writes)
    assert "writes.limits.bulk_max: 1 -> on" in str(rows(tmp_path, server.setup)[-1]["plan"])


async def test_what_waits_is_dropped_once_something_newer_is_recorded(tmp_path: Path) -> None:
    server = started(tmp_path, {"enabled": True})
    (tmp_path / HEAD_FILE).rename(tmp_path / "head.aside")
    log = log_of(server.service)
    assert not log.record(reload(server, SWITCHES).writes)
    (tmp_path / "head.aside").rename(tmp_path / HEAD_FILE)
    newer = reload(server, {**SWITCHES, "enabled": False})
    assert log.record(newer.writes)
    assert log.retry()
    assert log.holds(newer.writes)
    assert "writes.enabled: on -> not set" in str(rows(tmp_path, server.setup)[-1]["plan"])


@pytest.mark.parametrize("edited", [True, False])
async def test_a_retry_records_nothing_the_file_no_longer_holds(
    tmp_path: Path, edited: bool
) -> None:
    server = started(tmp_path, {"enabled": True})
    log = log_of(server.service)
    (tmp_path / HEAD_FILE).rename(tmp_path / "head.aside")
    waiting = reload(server, SWITCHES)
    assert not log.record(waiting.writes)
    (tmp_path / "head.aside").rename(tmp_path / HEAD_FILE)
    if edited:  # by hand, and no reload has seen it yet
        server.setup.write(config({**SWITCHES, "enabled": False}))
    before = len(rows(tmp_path, server.setup))
    assert log.retry() is not edited
    assert log.pending is edited
    assert (len(rows(tmp_path, server.setup)) > before) is not edited


async def test_a_retry_with_nothing_to_write_switches_nothing_on_from_a_file_that_moved_on(
    tmp_path: Path,
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    (tmp_path / HEAD_FILE).rename(tmp_path / "head.aside")
    same = reload(server, SWITCHES)
    assert not log.record(same.writes)
    (tmp_path / "head.aside").rename(tmp_path / HEAD_FILE)
    (tmp_path / "config.yaml").write_text("writes: [", encoding="utf-8")
    assert not log.retry()
    assert log.pending
    assert not log.open


async def test_a_record_that_is_taken_ends_the_silence_before_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    journal = server.service.journal
    now = [1000.0]
    monkeypatch.setattr(log, "_clock", lambda: now[0])
    shut = Refused(journal_module.Code.UNWRITABLE, "fake")
    with monkeypatch.context() as patch:
        patch.setattr(journal, "locked", lambda **_: shut)
        await log.look()
        now[0] += 100
        assert log.shut_for() == 100
    assert log.record(server.service.runtime.writes)
    with monkeypatch.context() as patch:
        patch.setattr(journal, "locked", lambda **_: shut)
        await log.look()
    assert log.shut_for() == 0


async def test_a_setting_put_back_after_a_busy_record_leaves_no_alarm(tmp_path: Path) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)

    def told() -> set[str]:
        return {m.key for m in server.service._health.messages() if m.key.startswith("writes:")}

    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        assert not log.record(reload(server, {**SWITCHES, "limits": {"bulk_max": 3}}).writes)
    finally:
        other.close()
    assert told() == {HEALTH_UNRECORDED, HEALTH_JOURNAL}
    before = len(rows(tmp_path, server.setup))
    assert log.record(reload(server, SWITCHES).writes)
    assert told() == set()
    assert len(rows(tmp_path, server.setup)) == before


# --- the one journal of a server ----------------------------------------------------------------


async def test_recovery_leaves_the_running_servers_own_change_alone(tmp_path: Path) -> None:
    server = started(tmp_path, SWITCHES)
    journal = server.service.journal
    assert log_of(server.service)._journal is journal
    lease = Lease(server.setup.db, journal.process)
    assert lease.acquire()
    journal.append_sending(new_attempt(), Entry(detail="open"), lease)
    lease.release()
    real = journal._wall
    later = lambda: real() + 3600  # noqa: E731 - the change is then old enough to be ended
    journal._wall = later
    cli.tend_journal(journal)
    assert [r["event"] for r in journal.rows()][-1] == "sending"
    # The control: a journal under another name ends it.
    assert Journal(server.setup.db, wall=later).recover() == 1


async def test_a_lone_surrogate_in_a_setting_is_recorded_once(tmp_path: Path) -> None:
    server = started(tmp_path, {"enabled": True})
    settings = write_settings.resolve({"tags": {"protected": ["a\ud800"]}})
    assert log_of(server.service).record(settings)
    before = len(rows(tmp_path, server.setup))
    assert log_of(server.service).record(settings)
    assert len(rows(tmp_path, server.setup)) == before
    assert Journal(server.setup.db).check().problem is None


# --- an entry and the instance it was made for --------------------------------------------------


def both(server: Server, *instances: dict[str, Any]) -> Runtime:
    server.setup.write(config(SWITCHES, instances=list(instances)))
    return server.setup.load()


OTHER = {**ARR, "name": "spare"}


async def test_an_entry_without_an_instance_is_told_and_recorded_when_one_appears(
    tmp_path: Path,
) -> None:
    server = Server(tmp_path, config(SWITCHES, instances=[OTHER]))
    log = log_of(server.service)
    log.record(server.service.runtime.writes)
    server.service.use(server.service.runtime)
    assert [m for m in server.setup.health.messages() if m.key == WRITES_HEALTH_KEY]
    assert "writes.instances.main" not in str(rows(tmp_path, server.setup))
    appeared = both(server, OTHER, ARR)
    server.service.use(appeared)
    assert server.service.action_instances(action()) == []  # nothing before the record
    assert log.record(appeared.writes)
    plan = str(rows(tmp_path, server.setup)[-1]["plan"])
    assert "writes.instances.main.local: not set -> on" in plan
    assert server.service.action_instances(action()) == [ARR["name"]]
    assert not [m for m in server.setup.health.messages() if m.key == WRITES_HEALTH_KEY]


async def test_an_instance_removed_and_added_again_is_recorded_both_times(tmp_path: Path) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    log.record(both(server, OTHER).writes)
    assert "writes.instances.main.local: on -> not set" in str(rows(tmp_path, server.setup)[-1])
    again = both(server, OTHER, ARR)
    assert not log.holds(again.writes)
    log.record(again.writes)
    assert "writes.instances.main.local: not set -> on" in str(rows(tmp_path, server.setup)[-1])


@pytest.mark.parametrize("changed", [{"url": "http://192.0.2.99:8989"}, {"kind": "other"}])
async def test_another_app_or_address_under_the_same_name_is_a_change(
    tmp_path: Path, changed: dict[str, str]
) -> None:
    server = started(tmp_path, SWITCHES)
    before = server.service.runtime.config.instances
    instance = before[0].model_copy(update=changed)
    now = write_settings.resolve(SWITCHES, [instance])
    log = log_of(server.service)
    assert not log.holds(now)
    log.record(now)
    assert "writes.instance_is.main: " in str(rows(tmp_path, server.setup)[-1]["plan"])
    assert "192.0.2" not in str(rows(tmp_path, server.setup))


# --- a snapshot that does not stay --------------------------------------------------------------


def drop_snapshot_writes(server: Server) -> None:
    with server.setup.db.transaction() as conn:
        conn.execute(
            "CREATE TRIGGER lose BEFORE INSERT ON writes_snapshot BEGIN SELECT RAISE(IGNORE); END"
        )


def no_more_than(monkeypatch: pytest.MonkeyPatch, journal: Journal, calls: int) -> None:
    """Fail, where a loop that has no end would go on."""
    real = journal.record_change
    seen: list[None] = []

    def counted(decide: Any, **kwargs: Any) -> bool:
        seen.append(None)
        assert len(seen) <= calls, "the record does not end"
        return real(decide)

    monkeypatch.setattr(journal, "record_change", counted)


async def test_a_record_that_is_not_found_again_counts_as_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = Server(tmp_path, config(SWITCHES))
    drop_snapshot_writes(server)
    no_more_than(monkeypatch, server.service.journal, 2)
    log = log_of(server.service)
    settings = server.service.runtime.writes
    assert not log.record(settings)
    assert log.pending
    assert not log.holds(settings)
    assert server.service.action_instances(action()) == []
    assert [m for m in server.setup.health.messages() if m.key == HEALTH_UNRECORDED]
    assert "not found again" in caplog.text
    assert len(rows(tmp_path, server.setup)) == 1


async def test_settings_once_recorded_are_off_after_a_record_that_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = started(tmp_path, SWITCHES)
    with server.setup.db.transaction() as conn:
        conn.execute("DELETE FROM writes_snapshot")
    drop_snapshot_writes(server)
    no_more_than(monkeypatch, server.service.journal, 1)
    assert not log_of(server.service).record(server.service.runtime.writes)
    assert server.service.action_instances(action()) == []


class Clock:
    now = 1000.0

    def __call__(self) -> float:
        return self.now


def lost(tmp_path: Path, clock: Clock) -> tuple[Server, ChangeLog, Runtime]:
    server = Server(tmp_path, config(SWITCHES))
    drop_snapshot_writes(server)
    log = ChangeLog(server.setup.db, server.service.journal, server.setup.health, clock=clock)
    runtime = server.service.runtime
    assert not log.record(runtime.writes)
    return server, log, runtime


async def test_over_a_day_a_record_that_is_not_kept_adds_few_rows(tmp_path: Path) -> None:
    clock = Clock()
    server, log, runtime = lost(tmp_path, clock)
    start = clock.now
    tried = [0]
    count = 1
    # The server's retry every 10 s, and a reload of the same settings every 10 minutes.
    for second in range(10, 86_401, 10):
        clock.now = start + second
        assert not log.retry()
        if second % 600 == 0:
            assert not log.record(runtime.writes)
        if second <= 7200 and (found := len(rows(tmp_path, server.setup))) > count:
            count = found
            tried.append(second)
            assert count <= 6, f"a row too many after {second} s"
    assert tried == [0, 10, 70, 370, 2170, 5770]
    assert len(rows(tmp_path, server.setup)) == 28
    assert log.pending
    assert not log.holds(runtime.writes)
    assert [m for m in server.setup.health.messages() if m.key == HEALTH_UNRECORDED]


async def test_new_settings_and_a_start_try_a_lost_record_from_the_first(tmp_path: Path) -> None:
    clock = Clock()
    server, log, _ = lost(tmp_path, clock)
    for wait in (10, 60, 300):
        clock.now += wait
        log.retry()
    assert len(rows(tmp_path, server.setup)) == 4
    other = reload(server, {**SWITCHES, "person_clients": ["a-client"]})
    assert not log.record(other.writes)  # at once
    assert len(rows(tmp_path, server.setup)) == 5
    clock.now += 9
    log.retry()
    assert len(rows(tmp_path, server.setup)) == 5
    clock.now += 1
    log.retry()
    assert len(rows(tmp_path, server.setup)) == 6  # 10 s again, not 30 minutes
    again = ChangeLog(server.setup.db, server.service.journal, Health(), clock=clock)
    assert not again.record(other.writes)
    assert len(rows(tmp_path, server.setup)) == 7


async def test_a_save_while_a_record_is_not_kept_is_made_without_a_row(tmp_path: Path) -> None:
    clock = Clock()
    server, log, runtime = lost(tmp_path, clock)
    made: list[None] = []
    assert not log.record(runtime.writes, source="web", write=lambda: made.append(None))
    assert made == [None]
    assert len(rows(tmp_path, server.setup)) == 1

    def fail() -> None:
        raise OSError("full")

    with pytest.raises(OSError, match="full"):
        log.record(runtime.writes, write=fail)
    with server.setup.db.transaction() as conn:
        conn.execute("DROP TRIGGER lose")
    clock.now += 10
    assert log.retry()
    assert log.holds(runtime.writes)


async def test_a_record_that_cannot_be_read_back_is_not_tried_at_the_quick_pace(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    server = Server(tmp_path, config(SWITCHES))
    drop_snapshot_writes(server)
    log = ChangeLog(server.setup.db, server.service.journal, server.setup.health, clock=clock)
    real = server.setup.db.writes_snapshot
    reads: list[None] = []

    def every_other_read_fails(**kwargs: Any) -> str | None:
        reads.append(None)
        if len(reads) % 2 == 0:
            raise DatabaseError("fake")
        return real()

    monkeypatch.setattr(server.setup.db, "writes_snapshot", every_other_read_fails)
    assert not log.record(server.service.runtime.writes)
    assert not log.retry()
    assert len(rows(tmp_path, server.setup)) == 1


# --- what a record that waits says --------------------------------------------------------------


def said(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name.startswith("mcparr.writes")]


def waiting_message(server: Server) -> list[str]:
    return [m.message for m in server.setup.health.messages() if m.key == HEALTH_UNRECORDED]


def locked(tmp_path: Path, clock: Clock, writes: object) -> tuple[Server, ChangeLog, Runtime]:
    """A journal with a row, locked, and ``writes`` waiting to be recorded."""
    server = started(tmp_path, {"enabled": True})
    (tmp_path / HEAD_FILE).rename(tmp_path / "head.aside")
    log = ChangeLog(server.setup.db, server.service.journal, server.setup.health, clock=clock)
    runtime = reload(server, writes)
    assert not log.record(runtime.writes)
    return server, log, runtime


def a_day(clock: Clock, log: ChangeLog, seconds: int = 86_400) -> None:
    """The server's retry every 10 seconds, for a day unless told."""
    start = clock.now
    for second in range(10, seconds + 1, 10):
        clock.now = start + second
        assert not log.retry()


async def test_a_locked_journal_is_logged_at_its_start_hourly_and_at_its_end(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    clock = Clock()
    server, log, _ = locked(tmp_path, clock, SWITCHES)
    a_day(clock, log)
    assert said(caplog) == ["the change settings were not recorded (locked)"] * 25
    caplog.clear()
    (tmp_path / "head.aside").rename(tmp_path / HEAD_FILE)
    assert log.retry()
    assert said(caplog) == ["the change settings are recorded again"]
    assert not waiting_message(server)


async def test_a_full_disk_adds_two_lines_an_hour_and_says_so(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    server = Server(tmp_path, config(SWITCHES))
    server.service.journal.monotonic = clock

    def full(*args: object, **kwargs: object) -> Any:
        raise OSError(errno.ENOSPC, "fake")

    monkeypatch.setattr(journal_module, "_directory_lock", full)
    log = ChangeLog(server.setup.db, server.service.journal, server.setup.health, clock=clock)
    assert not log.record(server.service.runtime.writes)
    a_day(clock, log)
    lines = said(caplog)
    assert lines.count("the journal was not written (OSError)") == 25
    assert lines.count("the change settings were not recorded (unwritable, disk full)") == 25
    assert len(lines) == 50
    assert ": the disk is full." in waiting_message(server)[0]


async def test_another_reason_is_logged_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    server, log, _ = locked(tmp_path, clock, SWITCHES)

    def fail(**kwargs: Any) -> str | None:
        raise DatabaseError("database error: OperationalError SQLITE_FULL")

    monkeypatch.setattr(server.setup.db, "writes_snapshot", fail)
    clock.now += 10
    log.retry()
    log.retry()
    assert said(caplog) == [
        "the change settings were not recorded (locked)",
        "the change settings were not recorded (DatabaseError, disk full)",
    ]


@pytest.mark.parametrize(
    "writes",
    [
        None,
        {**SWITCHES, "enabled": False},
        {"enabled": True, "instances": {"main": {"local": True}}},
    ],
)
async def test_with_nothing_switched_on_a_record_waits_in_silence(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, writes: object
) -> None:
    caplog.set_level(logging.INFO)
    clock = Clock()
    server = started(tmp_path, SWITCHES)
    (tmp_path / HEAD_FILE).rename(tmp_path / "head.aside")
    log = ChangeLog(server.setup.db, server.service.journal, server.setup.health, clock=clock)
    assert not log.record(reload(server, writes).writes)
    a_day(clock, log, 7_200)
    assert not waiting_message(server)
    assert said(caplog) == [
        "the change settings wait to be recorded (locked); nothing is switched on"
    ]
    (tmp_path / "head.aside").rename(tmp_path / HEAD_FILE)
    caplog.clear()
    assert log.retry()
    assert said(caplog) == ["the change settings are recorded again"]


async def test_switching_off_takes_the_message_away_and_on_brings_it_back(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    server, log, on = locked(tmp_path, clock, SWITCHES)
    assert waiting_message(server)
    assert not log.record(reload(server, {**SWITCHES, "enabled": False}).writes)
    assert not waiting_message(server)
    assert not log.record(on.writes)
    assert waiting_message(server)
    assert len(said(caplog)) == 3


@pytest.mark.parametrize(
    ("damage", "why"),
    [
        ("head", "as after the database was restored"),
        ("key", "the key that protects the journal is missing"),
        ("row", "the journal is damaged"),
    ],
)
async def test_the_message_says_what_it_means_and_where_to_look(
    tmp_path: Path, damage: str, why: str
) -> None:
    server = started(tmp_path, {"enabled": True})
    if damage == "row":
        with server.setup.db.transaction() as conn:
            conn.execute("DROP TRIGGER journal_no_update")
            conn.execute("UPDATE journal SET plan = 'altered'")
    else:
        (tmp_path / (HEAD_FILE if damage == "head" else KEY_FILE)).unlink()
    assert not log_of(server.service).record(reload(server, SWITCHES).writes)
    (message,) = waiting_message(server)
    assert message.startswith("Changes are off. MCParr reads your apps as before")
    assert why in message
    assert "`mcparr journal verify`" in message
    assert "the Journal page" in message
    assert str(tmp_path) not in message
    assert not any(c.isdigit() for c in message)


# --- a held value in the settings ---------------------------------------------------------------


def hold(
    monkeypatch: pytest.MonkeyPatch,
    *,
    users: tuple[str, ...] = (),
    passwords: tuple[str, ...] = (),
) -> None:
    held = HeldSecrets([*users, *passwords], watch=users, user_names=users)
    monkeypatch.setattr(McpService, "_held", property(lambda service: held))


def recorded_with(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: object, **held: Any
) -> tuple[Server, str]:
    server = Server(tmp_path, config(writes))
    hold(monkeypatch, **held)
    log = log_of(server.service)
    runtime = server.service.runtime
    assert log.record(runtime.writes)
    assert log.holds(runtime.writes)
    assert not log.vouched
    found = rows(tmp_path, server.setup)
    assert all(row["detail"] == "source: file" for row in found)
    return server, "; ".join(str(row["plan"]) for row in found)


DESTRUCTIVE: dict[str, Any] = {
    "enabled": True,
    "instances": {"main": {"destructive": True, "actions": {LOCAL: True}}},
}


@pytest.mark.parametrize("user", ["main", "fakearr", "on", "rites", "destructive"])
async def test_a_user_name_that_is_a_word_of_the_row_withholds_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, user: str
) -> None:
    _, plan = recorded_with(tmp_path, monkeypatch, DESTRUCTIVE, users=(user,))
    assert "writes.instances.main.destructive: not set -> on" in plan
    assert f"writes.instances.main.actions.{LOCAL}: not set -> on" in plan
    assert "withheld" not in plan


async def test_only_the_part_that_holds_a_value_is_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes = {
        **DESTRUCTIVE,
        "tags": {"protected": ["keep", "fake-tag-0000"]},
        "instances": {
            "main": {"destructive": True, "actions": {LOCAL: True, "fake_typed_0000": True}}
        },
    }
    secrets = ("main", "fake-tag-0000", "fake_typed_0000")
    _, plan = recorded_with(tmp_path, monkeypatch, writes, passwords=secrets)
    assert "writes.instances.[withheld].destructive: not set -> on" in plan
    assert f"writes.instances.[withheld].actions.{LOCAL}: not set -> on" in plan
    assert "writes.instances.[withheld].actions.[withheld]: not set -> on" in plan
    assert "writes.tags.protected: added [withheld], keep" in plan
    assert "fake" not in plan.replace("fakearr", "")


# Longer than what the journal keeps of a name.
LONG = "Al Owner " * 15


@pytest.mark.parametrize(
    ("held", "client"),
    [
        ({"users": ("admin",)}, "admin"),
        ({"passwords": ("admin",)}, "[withheld]"),
        ({}, LONG[:100]),
    ],
    ids=["user-name", "password", "long"],
)
async def test_the_name_of_who_saved_is_looked_at_the_same_way(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, held: dict[str, Any], client: str
) -> None:
    server = Server(tmp_path, config(SWITCHES))
    hold(monkeypatch, **held)
    actor = LONG if client == LONG[:100] else "admin"
    log = log_of(server.service)
    assert log.record(server.service.runtime.writes, source="web", actor=actor)
    (row,) = rows(tmp_path, server.setup)
    assert row["client"] == client


async def test_a_row_the_journal_would_withhold_is_not_written(tmp_path: Path) -> None:
    server = Server(tmp_path, config(SWITCHES))
    journal = Journal(server.setup.db, mask=str, holds=lambda text: True)
    health = Health()
    log = ChangeLog(server.setup.db, journal, health)
    assert not log.record(server.service.runtime.writes)
    assert not log.holds(server.service.runtime.writes)
    assert rows(tmp_path, server.setup) == []
    assert server.setup.db.writes_snapshot() is None
    (message,) = [m.message for m in health.messages() if m.key == HEALTH_UNRECORDED]
    assert "keeps hidden" in message


# --- a locked journal with nothing to record ----------------------------------------------------


async def test_a_locked_journal_offers_nothing_though_it_holds_the_settings(
    tmp_path: Path,
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    (tmp_path / HEAD_FILE).rename(tmp_path / "head.aside")
    assert not log.record(server.service.runtime.writes)
    assert server.service.action_instances(action()) == []  # the record was a look
    assert waiting_message(server)
    assert not log.retry()
    (tmp_path / "head.aside").rename(tmp_path / HEAD_FILE)
    assert log.retry()
    assert server.service.action_instances(action()) == [ARR["name"]]
    assert not waiting_message(server)


async def test_with_nothing_switched_on_the_journal_is_not_looked_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = started(tmp_path, None)

    def looked(**kwargs: Any) -> None:
        raise AssertionError("looked")

    monkeypatch.setattr(server.service.journal, "locked", looked)
    log = log_of(server.service)
    assert log.holds(server.service.runtime.writes)
    assert log.record(server.service.runtime.writes)


# --- the tries of a lost record -----------------------------------------------------------------


async def test_a_record_that_is_found_again_starts_the_tries_over(tmp_path: Path) -> None:
    clock = Clock()
    server, log, runtime = lost(tmp_path, clock)
    for wait in (10, 60):
        clock.now += wait
        log.retry()
    with server.setup.db.transaction() as conn:
        conn.execute("DROP TRIGGER lose")
    clock.now += 300
    assert log.retry()
    with server.setup.db.transaction() as conn:
        conn.execute("DELETE FROM writes_snapshot")
    drop_snapshot_writes(server)
    assert not log.record(runtime.writes)
    before = len(rows(tmp_path, server.setup))
    clock.now += 10
    log.retry()
    assert len(rows(tmp_path, server.setup)) == before + 1


async def test_a_retry_holds_the_lock_from_what_waits_to_its_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    clock = Clock()
    _, log, _ = lost(tmp_path, clock)
    free: list[bool] = []

    def record(*args: object, **kwargs: object) -> bool:
        other = threading.Thread(target=lambda: free.append(log._lock.acquire(blocking=False)))
        other.start()
        other.join()
        return False

    monkeypatch.setattr(log, "record", record)
    log.retry()
    assert free == [False]


async def test_a_journal_that_cannot_be_looked_at_is_logged_once_an_hour(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    clock = Clock()
    server = started(tmp_path, SWITCHES)
    server.service.journal.monotonic = clock
    log = log_of(server.service)

    def denied(*args: object, **kwargs: object) -> Any:
        raise PermissionError("fake")

    monkeypatch.setattr(journal_module, "_directory_lock", denied)
    for _ in range(3):
        await log.look()
        assert server.service.action_instances(action()) == []
    assert said(caplog).count("the journal was not looked at") == 1
    clock.now += 3600
    await log.look()
    assert said(caplog).count("the journal was not looked at") == 2


async def test_a_failure_after_a_recovery_is_logged_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = started(tmp_path, SWITCHES)
    journal = server.service.journal
    journal.monotonic = Clock()  # no time passes between the two failures

    def fail() -> None:
        with monkeypatch.context() as patched:

            def denied(*args: object, **kwargs: object) -> Any:
                raise PermissionError("fake")

            patched.setattr(journal_module, "_directory_lock", denied)
            with pytest.raises(Refused):
                journal.record("refused", Entry())

    fail()
    fail()
    journal.check()
    fail()
    assert said(caplog).count("the journal was not written (PermissionError)") == 2


@pytest.mark.parametrize("code", ["SQLITE_FULL", "SQLITE_IOERR_SHMSIZE"])
async def test_a_full_disk_is_named_whichever_way_the_database_says_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, code: str
) -> None:
    server = Server(tmp_path, config(SWITCHES))

    def full(**kwargs: Any) -> str | None:
        raise DatabaseError(f"database error: OperationalError {code}")

    monkeypatch.setattr(server.setup.db, "writes_snapshot", full)
    assert not log_of(server.service).record(server.service.runtime.writes)
    assert ": the disk is full." in waiting_message(server)[0]


# --- what is kept in memory ---------------------------------------------------------------------


@contextlib.contextmanager
def held_lock(data_dir: Path) -> Iterator[None]:
    """Another process has the journal's lock on the data directory."""
    fd = os.open(data_dir, os.O_RDONLY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        os.close(fd)


STOOD_SECONDS = 2.0


@contextlib.asynccontextmanager
async def watching_the_loop(folder: Path, blocked: list[float]) -> AsyncIterator[None]:
    """Into ``blocked``, each time the event loop took no turn for :data:`STOOD_SECONDS` while a
    thread that writes to the same disk went on: the loop was held up, not the machine."""
    went: list[float] = []
    over = threading.Event()

    def machine() -> None:
        with (folder / "machine-tick").open("wb", buffering=0) as file:
            while not over.wait(0.05):
                file.seek(0)
                file.write(b".")
                os.fsync(file.fileno())
                went.append(time.monotonic())

    async def tick() -> None:
        last = time.monotonic()
        while True:
            await anyio.sleep(0.01)
            now = time.monotonic()
            if now - last > STOOD_SECONDS:
                seen = [last, *(at for at in went if last < at < now), now]
                if max(b - a for a, b in itertools.pairwise(seen)) < STOOD_SECONDS / 2:
                    blocked.append(now - last)
            last = now

    other = threading.Thread(target=machine)
    other.start()
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(tick)
            await anyio.sleep(0.05)
            yield
            await anyio.sleep(0.05)
            group.cancel_scope.cancel()
    finally:
        over.set()
        other.join()


async def test_a_held_lock_holds_up_no_request_and_not_the_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    who = Tier.DESTRUCTIVE.value
    waits = LockWaits(monkeypatch)

    async def others(c: Any, headers: dict[str, str]) -> list[str]:
        with anyio.fail_after(60):  # not a measure: it ends a hang
            found = names(await ask(c, headers, "tools/list"))
            read = await ask(c, headers, "tools/call", name="stack_health", arguments={})
        assert not message(read)["result"].get("isError")
        return found

    async def call(c: Any, headers: dict[str, str], results: list[dict[str, Any]]) -> None:
        with anyio.fail_after(60):
            called = await ask(c, headers, "tools/call", name=LOCAL, arguments={})
        results.append(message(called)["result"])

    refused: list[dict[str, Any]] = []
    unknown: list[dict[str, Any]] = []
    blocked: list[float] = []
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, who)
        # A session of its own for the call that waits: ``ask`` gives every request the same id.
        waiting = await server.session(c, who)
        with held_lock(tmp_path):
            try:
                async with watching_the_loop(tmp_path, blocked):
                    async with anyio.create_task_group() as group:
                        # By what was last seen. The action is still offered, so its call is
                        # previewed: it waits for the journal in a preview's thread.
                        group.start_soon(call, c, waiting, refused)
                        with anyio.fail_after(60):
                            while not waits.threads:
                                await anyio.sleep(0.01)
                        await others(c, headers)
                        assert refused == []  # they were answered while it still waited
                        waits.go.set()
                    assert refused[0]["content"][0]["text"] == f"{LOCAL}: {LOCKED}"
                    # From here a thread that finds the lock held stands still again. A request
                    # that waited for it is answered only once it gives up, which is recorded.
                    waits.go.clear()
                    await log.look()  # which gives up on its own thread, still waiting
                    found = await others(c, headers)
                    await call(c, headers, unknown)
            finally:
                waits.go.set()
        assert not waits.gave_up, "something waited for a thread that waited for the lock"
        assert blocked == [], "the event loop was held up"
        assert LOCAL not in found
        assert "no tool named" in str(unknown[0])
        assert not log.open
    assert threading.get_ident() not in waits.threads  # the loop never found the lock held


async def test_a_read_call_computes_no_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = started(tmp_path, SWITCHES)
    computed: list[None] = []
    real = McpService._offered_actions

    def counted(service: McpService, request: object) -> Any:
        computed.append(None)
        return real(service, request)

    monkeypatch.setattr(McpService, "_offered_actions", counted)
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, Tier.DESTRUCTIVE.value)
        # The greeting of the session asked what this caller is offered.
        computed.clear()
        await ask(c, headers, "tools/call", name="stack_health", arguments={})
        await ask(c, headers, "tools/call", name="no_such_tool", arguments={})
        assert computed == []
        await ask(c, headers, "tools/call", name=LOCAL, arguments={})
        assert computed == [None]


async def test_the_list_follows_the_lock_and_the_clients_are_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "JOURNAL_LOOK_SECONDS", 0.02)
    server = started(tmp_path, SWITCHES)
    spec = action()
    told: list[list[str]] = []

    async def notify() -> None:
        told.append(server.service.action_instances(spec))

    monkeypatch.setattr(server.service, "notify_tools_changed", notify)

    async def until(count: int) -> None:
        with anyio.fail_after(30):
            while len(told) < count:
                await anyio.sleep(0.01)

    async with anyio.create_task_group() as group:
        group.start_soon(cli._watch_journal_forever, server.service)
        await anyio.sleep(0.2)
        assert told == []
        with held_lock(tmp_path):
            await until(1)
        await until(2)
        group.cancel_scope.cancel()
    assert told[:2] == [[], [ARR["name"]]]


async def test_nothing_switched_on_is_not_looked_at_by_the_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "JOURNAL_LOOK_SECONDS", 0.01)
    server = started(tmp_path, {**SWITCHES, "enabled": False})
    looked: list[None] = []

    async def look() -> None:
        looked.append(None)

    monkeypatch.setattr(log_of(server.service), "look", look)
    async with anyio.create_task_group() as group:
        group.start_soon(cli._watch_journal_forever, server.service)
        await anyio.sleep(0.1)
        group.cancel_scope.cancel()
    assert looked == []


async def test_nothing_is_open_before_the_journal_was_asked(tmp_path: Path) -> None:
    server = Server(tmp_path, config(SWITCHES))
    assert not log_of(server.service).open


async def test_a_look_that_takes_too_long_counts_as_locked_and_is_not_joined(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(changes_module, "LOOK_SECONDS", 0.1)
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    assert log.open
    done = threading.Event()
    asked: list[None] = []

    def hangs() -> None:
        asked.append(None)
        done.wait(10)

    monkeypatch.setattr(server.service.journal, "locked", hangs)
    await log.look()
    assert not log.open
    await log.look()
    assert not log.open
    assert asked == [None]
    done.set()


async def test_a_look_that_fails_counts_as_locked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)

    def fails() -> None:
        raise ValueError("fake")

    monkeypatch.setattr(server.service.journal, "locked", fails)
    for _ in range(3):
        await log.look()
        assert not log.open
    assert said(caplog).count("the journal was not looked at") == 1


# --- nothing wanted -----------------------------------------------------------------------------


@pytest.mark.parametrize(("writes", "shown"), [({"enabled": True}, False), (SWITCHES, True)])
async def test_a_journal_that_cannot_be_written_says_nothing_where_nothing_is_wanted(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: object, shown: bool
) -> None:
    def denied(*args: object) -> Any:
        raise PermissionError("fake")

    monkeypatch.setattr(journal_module, "_make_key", denied)
    server = Server(tmp_path, config(writes))
    log = log_of(server.service)
    assert not log.record(server.service.runtime.writes)
    keys = {m.key for m in server.setup.health.messages()}
    assert (journal_module.HEALTH_JOURNAL in keys) is shown
    assert (HEALTH_UNRECORDED in keys) is shown


async def test_a_new_reason_is_logged_where_nothing_is_switched_on(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.INFO)
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    (tmp_path / HEAD_FILE).rename(tmp_path / "head.aside")
    off = reload(server, {**SWITCHES, "enabled": False})
    assert not log.record(off.writes)
    (tmp_path / KEY_FILE).rename(tmp_path / "key.aside")
    assert not log.record(off.writes)
    assert [line.split("(")[1].split(")")[0] for line in said(caplog)] == ["locked", "no_key"]


# --- what a row holds ---------------------------------------------------------------------------


@pytest.mark.parametrize("value", [90210421, "fake-word-0"])
async def test_a_held_value_that_is_a_setting_s_value_is_not_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, value: object
) -> None:
    writes = {"enabled": True, "limits": {"bulk_max": value}}
    _, plan = recorded_with(tmp_path, monkeypatch, writes, passwords=(str(value),))
    assert str(value) not in plan
    assert "writes.limits.bulk_max: not set -> [withheld]" in plan
    assert "writes.enabled: not set -> on" in plan


async def test_a_tag_shaped_like_an_address_is_masked_in_its_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    writes = {"enabled": True, "tags": {"allowed": ["kids", "user@example.com", "192.0.2.7"]}}
    _, plan = recorded_with(tmp_path, monkeypatch, writes)
    assert "writes.tags.allowed: added " in plan
    assert "kids" in plan
    assert "user@example.com" not in plan
    assert "192.0.2.7" not in plan


async def test_a_held_value_in_the_client_s_address_does_not_block_the_record(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = Server(tmp_path, config(SWITCHES))
    hold(monkeypatch, passwords=("192.0.2.77",))
    log = log_of(server.service)
    assert log.record(server.service.runtime.writes, source="web", address="192.0.2.77")
    (row,) = rows(tmp_path, server.setup)
    assert "192.0.2.77" not in str(row)
    assert "writes.enabled: not set -> on" in str(row["plan"])


# --- after a failure, nothing counts as recorded ------------------------------------------------


async def test_a_switch_back_on_that_cannot_be_recorded_offers_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)

    def denied(*args: object) -> None:
        raise PermissionError("fake")

    with monkeypatch.context() as patched:
        patched.setattr(journal_module, "_write_head", denied)
        off = reload(server, {**SWITCHES, "enabled": False})
        server.service.use(off)
        assert not log.record(off.writes)  # the row is committed, the head is not
        on = reload(server, SWITCHES)
        server.service.use(on)
        assert not log.record(on.writes)
        assert "writes.enabled: on -> not set" in str(rows(tmp_path, server.setup)[-1]["plan"])
        assert waiting_message(server)
        await log.look()  # the journal reads well, as far as a look can tell
        assert log.open
        assert server.service.action_instances(action()) == []
    assert log.retry()
    assert server.service.action_instances(action()) == [ARR["name"]]


async def test_a_reading_that_goes_stale_after_a_row_leaves_nothing_recorded(
    tmp_path: Path,
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    before = server.service.runtime.writes
    actions = {f"fakearr_action_number_{n:03}": True for n in range(150)}
    many = reload(server, {"enabled": True, "instances": {"main": {"actions": actions}}})
    asked: list[None] = []

    def once() -> bool:
        asked.append(None)
        return len(asked) == 1

    assert not log.record(many.writes, current=once)
    assert len(rows(tmp_path, server.setup)) == 2
    assert not log.holds(before)


# --- a busy journal is not waited for -----------------------------------------------------------


@contextlib.contextmanager
def held_database(server: Server) -> Iterator[None]:
    """Another process is writing to the database."""
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        yield
    finally:
        other.close()


@contextlib.contextmanager
def held_whole_database(server: Server) -> Iterator[None]:
    """Another program has the database to itself, so that not even a read gets in."""
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    try:
        other.execute("PRAGMA locking_mode=EXCLUSIVE")
        other.execute("BEGIN IMMEDIATE")
        yield
    finally:
        other.close()


@contextlib.contextmanager
def held_in_process(server: Server) -> Iterator[None]:
    """Another thread of this process is at the journal, as the hourly check is."""
    lock = server.service.journal._lock
    lock.acquire()
    release = threading.Timer(6, lock.release)
    release.start()
    try:
        yield
    finally:
        if release.is_alive():
            release.cancel()
            lock.release()


@pytest.mark.parametrize("busy", ["directory", "database", "whole", "process"])
@pytest.mark.parametrize("enabled", [True, False])
async def test_a_record_does_not_wait_for_a_busy_journal(
    tmp_path: Path, busy: str, enabled: bool
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    changed = reload(server, {**SWITCHES, "enabled": enabled, "tags": {"allowed": ["kids"]}})
    held: dict[str, Callable[[], contextlib.AbstractContextManager[None]]] = {
        "directory": lambda: held_lock(tmp_path),
        "database": lambda: held_database(server),
        "whole": lambda: held_whole_database(server),
        "process": lambda: held_in_process(server),
    }
    with held[busy]():
        start = time.monotonic()
        assert not log.record(changed.writes)
        assert time.monotonic() - start < 3
    assert log.retry()
    assert log.holds(changed.writes)
    assert "writes.tags.allowed" in str(rows(tmp_path, server.setup)[-1]["plan"])


# --- the looks and the notices ------------------------------------------------------------------


async def test_a_look_older_than_a_record_is_dropped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(changes_module, "LOOK_SECONDS", 30.0)
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    real = server.service.journal.locked
    entered, go = threading.Event(), threading.Event()

    def slow(*, wait: float | None = None) -> Refused | None:
        if wait is not None:
            return real(wait=wait)  # the record's own
        found = real()
        entered.set()
        go.wait(20)
        return found

    monkeypatch.setattr(server.service.journal, "locked", slow)
    async with anyio.create_task_group() as group:
        group.start_soon(log.look)
        assert await anyio.to_thread.run_sync(entered.wait, 20)
        (tmp_path / HEAD_FILE).rename(tmp_path / "head.aside")
        assert not log.record(server.service.runtime.writes)
        go.set()
    assert not log.open


async def test_slow_looks_are_logged_once_and_the_answer_after_them_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    server = started(tmp_path, SWITCHES)
    log = log_of(server.service)
    go = threading.Event()
    monkeypatch.setattr(server.service.journal, "locked", lambda: go.wait(20) and None)

    async def returned() -> None:
        with anyio.fail_after(10):
            while log._looking.locked():
                await anyio.sleep(0.01)

    monkeypatch.setattr(changes_module, "LOOK_SECONDS", 0.1)
    for _ in range(2):  # each asks the journal and times out itself
        go.clear()
        await log.look()
        go.set()
        await returned()
        assert not log.open
    assert said(caplog) == [
        "the journal did not answer in 0.1 seconds; no action is offered until it does"
    ]
    monkeypatch.setattr(changes_module, "LOOK_SECONDS", 20.0)
    caplog.clear()
    for _ in range(2):
        await log.look()
    assert log.open
    assert said(caplog) == ["the journal answers again"]


async def test_each_read_of_the_snapshot_in_a_record_has_the_short_wait(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = started(tmp_path, SWITCHES)
    real = server.setup.db.writes_snapshot
    asked: list[float | None] = []

    def snapshot(*, busy: float | None = None) -> str | None:
        asked.append(busy)
        return real(busy=busy)

    monkeypatch.setattr(server.setup.db, "writes_snapshot", snapshot)
    changed = reload(server, {**SWITCHES, "tags": {"allowed": ["kids"]}})
    assert log_of(server.service).record(changed.writes)
    # Before the row, and the read back after it.
    assert asked == [changes_module.RECORD_WAIT_SECONDS] * 2


async def test_a_notice_no_client_takes_does_not_stop_the_watch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(cli, "JOURNAL_LOOK_SECONDS", 0.02)
    monkeypatch.setattr(reload_module, "NOTIFY_SECONDS", 0.05)
    server = started(tmp_path, SWITCHES)
    told: list[None] = []

    async def never() -> None:
        told.append(None)
        await anyio.sleep_forever()

    monkeypatch.setattr(server.service, "notify_tools_changed", never)

    async def until(count: int) -> None:
        with anyio.fail_after(30):
            while len(told) < count:
                await anyio.sleep(0.01)

    async with anyio.create_task_group() as group:
        group.start_soon(cli._watch_journal_forever, server.service)
        with held_lock(tmp_path):
            await until(1)
        await until(2)
        group.cancel_scope.cancel()


async def test_a_notice_no_client_takes_does_not_stop_the_retries(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(cli, "CHANGE_RETRY_SECONDS", 0.01)
    monkeypatch.setattr(reload_module, "NOTIFY_SECONDS", 0.05)
    tried: list[None] = []

    class Changes:
        pending = True

        def retry(self) -> bool:
            tried.append(None)
            return True

    class Service:
        change_log = Changes()

        async def notify_tools_changed(self) -> None:
            await anyio.sleep_forever()

    async with anyio.create_task_group() as group:
        group.start_soon(cli._retry_changes_forever, Service())  # type: ignore[arg-type]
        with anyio.fail_after(30):
            while len(tried) < 3:
                await anyio.sleep(0.01)
        group.cancel_scope.cancel()


async def test_the_watch_goes_on_after_what_it_does_not_expect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(cli, "JOURNAL_LOOK_SECONDS", 0.01)
    server = started(tmp_path, SWITCHES)
    looked: list[None] = []

    async def fails() -> None:
        looked.append(None)
        raise RuntimeError("fake")

    monkeypatch.setattr(log_of(server.service), "look", fails)
    async with anyio.create_task_group() as group:
        group.start_soon(cli._watch_journal_forever, server.service)
        with anyio.fail_after(30):
            while len(looked) < 3:
                await anyio.sleep(0.01)
        group.cancel_scope.cancel()
    assert [r.getMessage() for r in caplog.records if r.name == "mcparr.cli"] == [
        "the journal of changes was not watched"
    ]


async def test_a_look_with_a_short_wait_does_not_wait_for_the_database(tmp_path: Path) -> None:
    server = started(tmp_path, SWITCHES)
    with held_whole_database(server):
        start = time.monotonic()
        assert server.service.journal.locked(wait=0.2) is not None
        assert time.monotonic() - start < 3


async def test_a_list_of_more_names_than_a_save_takes_is_recorded_whole(tmp_path: Path) -> None:
    def names(lead: str) -> list[str]:
        return [f"{lead}{n:03}".ljust(100, "x") for n in range(200)]

    boxes = {"restartable": names("r"), "safe_to_bounce": names("r"), "essential": names("e")}
    writes = {
        "enabled": True,
        "tags": {"allowed": names("a"), "protected": names("p")},
        "docker": {ARR["name"]: boxes},
    }
    server = started(tmp_path, writes)
    items = [i for row in rows(tmp_path, server.setup) for i in str(row["plan"]).split("; ")]
    listed_as = [("tags.allowed", names("a")), ("tags.protected", names("p"))]
    listed_as += [(f"docker.{ARR['name']}.{key}", list(value)) for key, value in boxes.items()]
    for key, every in listed_as:
        lead = f"writes.{key}: added "
        found = [n for i in items if i.startswith(lead) for n in i[len(lead) :].split(", ")]
        assert found == every
    assert not any("[cut" in item for item in items)
    assert log_of(server.service).holds(server.service.runtime.writes)


@pytest.mark.parametrize(
    ("before", "after", "said"),
    [
        (["b", "a"], ["a", "c"], ["added c", "removed b"]),
        (["b", "a"], None, ["removed b, a"]),
        (None, ["a"], ["added a"]),
        (["a", "b"], ["b", "a"], ["the same names, written another way"]),
        ("every tag", ["a"], ["every tag -> listed names", "added a"]),
        (["a"], "every tag", ["listed names -> every tag"]),
        (None, "every tag", ["not set -> every tag"]),
        ("every tag", None, ["every tag -> not set"]),
    ],
)
def test_what_is_said_of_a_list(before: object, after: object, said: list[str]) -> None:
    key = "writes.tags.protected"
    old = {} if before is None else {key: before}
    new = {} if after is None else {key: after}
    found = changes._differences(old, new)  # type: ignore[arg-type]
    assert [text for _, text, _ in found] == [f"{key}: {one}" for one in said]
    assert found[-1][2] == after


def test_every_item_of_a_long_list_leaves_fewer_to_write() -> None:
    key = "writes.tags.allowed"
    old: Policy = {key: [f"old-{n:03}".ljust(90, "x") for n in range(40)]}
    new: Policy = {key: [f"new-{n:03}".ljust(90, "x") for n in range(40)]}
    found = changes._differences(old, new)
    assert len(found) > 4
    for done, (_, _, stands) in enumerate(found[:-1], start=1):
        assert stands is not None
        left = changes._differences({key: stands}, new)
        assert [text for _, text, _ in left] == [text for _, text, _ in found[done:]]


def test_a_value_that_is_cut_says_so() -> None:
    ((_, text, _),) = changes._differences({}, {"writes.acting_user.main": "u" * 900})
    assert len(text) == 600
    assert text.endswith(" [cut]")
