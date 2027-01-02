"""The time limit on the main switch (``writes.enabled_until``), with a clock that the tests
move."""

from __future__ import annotations

import functools
import re
import time
from datetime import UTC, date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, cast

import anyio
import mcp_types as types
import pytest
import yaml
from mcp import Client
from test_service import ARR, make_setup
from test_stop import _Captured, _free_port, _write_server

from mcparr import cli, reasons, yamlstrict
from mcparr.cli import tool_names
from mcparr.config import ConfigError, Instance
from mcparr.credentials import open_credential_file
from mcparr.db import Database, DatabaseError
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.reload import Reloader
from mcparr.service import McpService
from mcparr.web import instances as inst
from mcparr.web.instances import InstanceError
from mcparr.web.writes import page_view, plan_patch, plan_writes, save_writes
from mcparr.writes import limits, shipped
from mcparr.writes import settings as write_settings
from mcparr.writes.changes import ChangeLog
from mcparr.writes.journal import Journal
from mcparr.writes.limits import FAILURES
from mcparr.writes.preview import TIME_LIMIT
from mcparr.writes.settings import ENDED_AT_LIMIT, NOT_SENT_AT_LIMIT, resolve
from writes.arr_rig import ArrRig, switches
from writes.confirm_rig import SEND, Held, at_read, confirmed, previewed, running
from writes.person_rig import Hanging, make_rig, person_document, serving
from writes.person_rig import said as person_said
from writes.preview_rig import INSTANCE, NAME, SWITCHES, Rig, code_of, document, said
from writes.test_action_arr_whole import DELEGABLE, Case
from writes.test_person_2026 import legs
from writes.test_person_ends import puts
from writes.test_tier_http import ask, names

pytestmark = pytest.mark.anyio

HOUR = 3600


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class Clock:
    def __init__(self) -> None:
        self.now = float(int(time.time()))

    def __call__(self) -> float:
        return self.now


@pytest.fixture(autouse=True)
def clock(monkeypatch: pytest.MonkeyPatch) -> Clock:
    found = Clock()
    monkeypatch.setattr(write_settings, "_clock", found)
    monkeypatch.setattr(write_settings, "_ENDED", set())
    monkeypatch.setattr(write_settings, "_ENDS_SEEN", [])
    return found


def stamp(at: float) -> str:
    return datetime.fromtimestamp(at, UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def limited(at: float, writes: dict[str, Any] = SWITCHES) -> dict[str, Any]:
    return {**writes, "enabled_until": stamp(at)}


def rig_of(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock) -> Rig:
    return Rig(tmp_path, monkeypatch, config=document(limited(clock.now + HOUR)))


def person_rig_of(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock) -> Rig:
    writes = limited(clock.now + HOUR, person_document()["writes"])
    return make_rig(tmp_path, monkeypatch, config=person_document(writes))


def refusals(rig: Rig) -> list[tuple[object, object]]:
    return [(r["event"], r["detail"]) for r in rig.rows() if r["event"] == "refused"]


def settings_rows(rig: Rig) -> list[tuple[str, object, object]]:
    return [
        (str(r["plan"]), r["detail"], r["client"])
        for r in Journal(rig.db).rows()
        if r["event"] == "config"
    ]


def activity_reasons(rig: Rig) -> list[str | None]:
    """Why each refused call was refused, newest first."""
    return [e.reason for e in rig.db.recent_activity() if e.outcome == "refused"]


def lapse(clock: Clock) -> None:
    clock.now += HOUR


# --- the reader ----------------------------------------------------------------------------------


def of(writes: object) -> write_settings.WriteSettings:
    return resolve(writes)


def test_no_key_is_no_limit(clock: Clock) -> None:
    settings = of(SWITCHES)
    clock.now += 10_000 * HOUR
    assert settings.enabled
    assert settings.wants_changes
    assert not settings.ended


def test_the_switch_is_on_until_its_end_and_off_from_it(clock: Clock) -> None:
    settings = of(limited(clock.now + HOUR))
    clock.now += HOUR - 1
    assert settings.enabled
    assert settings.wants_changes
    clock.now += 1
    assert not settings.enabled
    assert not settings.wants_changes
    assert settings.ended
    assert settings.instances == of(SWITCHES).instances


def test_an_end_once_seen_stays_when_the_clock_is_set_back(clock: Clock) -> None:
    writes = limited(clock.now + HOUR)
    assert of(writes).enabled
    lapse(clock)
    assert of(writes).ended
    clock.now -= 2 * HOUR
    assert of(writes).ended
    assert not of(writes).enabled


@pytest.mark.parametrize(
    "value",
    [
        None,
        "",
        "tomorrow",
        3600,
        True,
        "2099-01-01T00:00:00",
        "2099-01-01T00:00:00+02:00",
        "2099-13-01T00:00:00Z",
        "2099-01-01",
        date(2099, 1, 1),
        datetime(2099, 1, 1),
        datetime(2099, 1, 1, tzinfo=timezone(timedelta(hours=2))),
    ],
)
def test_a_time_that_cannot_be_read_keeps_changes_off(value: object) -> None:
    settings = of({**SWITCHES, "enabled_until": value})
    assert not settings.enabled
    assert not settings.wants_changes
    assert [p.split(":")[0] for p in settings.problems] == ["writes.enabled_until"]


@pytest.mark.parametrize(
    "written", ["'2099-01-01T00:00:00Z'", "2099-01-01T00:00:00Z", "2099-01-01 00:00:00+00:00"]
)
def test_a_utc_time_is_read_quoted_or_not(written: str) -> None:
    settings = of(yamlstrict.load(f"enabled: true\nenabled_until: {written}\n"))
    assert settings.enabled
    assert not settings.problems
    assert settings.until == datetime(2099, 1, 1, tzinfo=UTC).timestamp()


def test_no_shipped_action_is_on_after_the_end(clock: Clock) -> None:
    for action in shipped.ACTIONS:
        writes = {
            "enabled": True,
            "enabled_until": stamp(clock.now + HOUR),
            "instances": {"one": {action.cls.value: True, "actions": {action.name: True}}},
        }
        settings = of(writes)
        instance = Instance(kind=action.service, name="one", url="http://192.0.2.9:1")
        assert settings.on(action, instance), action.name
        clock.now += HOUR
        assert not settings.on(action, instance), action.name
        assert settings.instances_on(action, [instance]) == []
        clock.now -= HOUR
        write_settings._ENDED.clear()


def test_the_record_names_the_end(clock: Clock) -> None:
    end = clock.now + HOUR
    settings = of(limited(end))
    shown = write_settings.shown_time(end)
    assert settings.policy()["writes.enabled"] is True
    assert settings.policy()["writes.enabled_until"] == shown
    lapse(clock)
    assert settings.policy()["writes.enabled"] == "off at its time limit"
    assert settings.policy()["writes.enabled_until"] == shown


# --- a code from before the end ------------------------------------------------------------------


async def test_a_code_confirmed_after_the_end_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    async with running(rig) as c:
        code = await previewed(c)
        lapse(clock)
        result = await c.call(confirmed(code))
        again = await c.call(confirmed(code))
    assert result["isError"]
    assert ENDED_AT_LIMIT in said(result)
    assert ENDED_AT_LIMIT in said(again)
    assert puts(rig) == 0
    assert refusals(rig) == [("refused", "voided")]


async def test_a_code_from_before_the_end_is_dead_after_turning_on_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    async with running(rig) as c:
        code = await previewed(c)
        lapse(clock)
        rig.reload(document(limited(clock.now + HOUR)))
        assert rig.service.runtime.writes.enabled
        read = len(rig.sonarr.log)
        result = await c.call(confirmed(code))
    assert ENDED_AT_LIMIT in said(result)
    # A dead preview is refused before the app is read again.
    assert len(rig.sonarr.log) == read
    assert puts(rig) == 0
    assert refusals(rig) == [("refused", "voided")]


async def test_a_preview_made_after_an_end_is_confirmed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    async with running(rig) as c:
        lapse(clock)
        rig.reload(document(limited(clock.now + HOUR)))
        result = await c.call(confirmed(await previewed(c)))
    assert "The change was made." in said(result), said(result)


async def test_a_code_from_before_the_end_is_dead_where_its_action_is_off_since(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    async with running(rig) as c:
        code = await previewed(c)
        lapse(clock)
        off = {**SWITCHES, "instances": {}}
        rig.reload(document(limited(clock.now + HOUR, off)))
        result = await c.call(confirmed(code))
    assert ENDED_AT_LIMIT in said(result)
    assert puts(rig) == 0
    assert refusals(rig) == [("refused", "voided")]


async def test_the_end_while_the_confirmation_waits_is_no_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """Between the looks before the target's lock and the gate under it."""
    rig = rig_of(tmp_path, monkeypatch, clock)
    harness = rig.service.harness
    assert harness is not None
    real = harness.limits.confirm
    async with running(rig) as c:
        code = await previewed(c)

        def then_lapse(subject: Any) -> Any:
            found = real(subject)
            lapse(clock)
            return found

        monkeypatch.setattr(harness.limits, "confirm", then_lapse)
        result = await c.call(confirmed(code))
    assert ENDED_AT_LIMIT in said(result)
    assert puts(rig) == 0
    assert refusals(rig) == [("refused", "voided")]


async def test_a_limit_made_longer_before_the_end_keeps_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    async with running(rig) as c:
        code = await previewed(c)
        rig.reload(document(limited(clock.now + 4 * HOUR)))
        lapse(clock)
        result = await c.call(confirmed(code))
    assert not result.get("isError"), said(result)
    assert puts(rig) == 1


@pytest.mark.parametrize("read", [1, 2])
async def test_the_end_during_a_read_of_the_app_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, read: int
) -> None:
    """The first read is the preview's, the second the confirmation's."""
    rig = rig_of(tmp_path, monkeypatch, clock)
    at_read(rig, read, functools.partial(lapse, clock))
    async with running(rig) as c:
        result = await c.call()
        if read == 2:
            result = await c.call(confirmed(result["structuredContent"]["confirm_token"]))
    assert result["isError"]
    assert ENDED_AT_LIMIT in said(result)
    assert "confirm_token" not in str(result.get("structuredContent"))
    assert puts(rig) == 0
    assert refusals(rig) == [("refused", "gate" if read == 1 else "voided")]


async def test_the_end_right_before_the_send_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    real = rig.service.journal.append_sending

    def then_lapse(*args: Any, **kwargs: Any) -> int:
        epoch = real(*args, **kwargs)
        lapse(clock)
        return epoch

    monkeypatch.setattr(rig.service.journal, "append_sending", then_lapse)
    async with running(rig) as c:
        result = await c.call(confirmed(await previewed(c)))
    assert f"Nothing was sent: {ENDED_AT_LIMIT}" in said(result)
    assert ".." not in said(result)
    assert puts(rig) == 0
    assert [r["outcome"] for r in rig.rows() if r["event"] == "settled"] == ["failed"]


async def test_a_send_under_way_at_the_end_is_finished_and_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    held = Held(rig)
    results: list[dict[str, Any]] = []
    async with running(rig) as c:
        code = await previewed(c)

        async def confirm() -> None:
            results.append(await c.call(confirmed(code)))

        async with anyio.create_task_group() as group:
            group.start_soon(confirm)
            await held.arrived.wait()
            lapse(clock)
            held.release()
    assert "The change was made." in said(results[0])
    assert [r["outcome"] for r in rig.rows() if r["event"] == "settled"] == ["applied"]
    assert rig.sonarr.faults[SEND] is held


# --- the list of tools, the lease, stdio ---------------------------------------------------------


async def listed_now(c: Any) -> set[str]:
    headers = await c.headers("local")
    return set(names(await ask(c.http, headers, "tools/list")))


async def test_the_action_leaves_the_list_and_the_lease_is_let_go(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    harness = rig.service.harness
    assert harness is not None
    async with running(rig) as c:
        assert NAME in await listed_now(c)
        harness._lease_turn()
        assert harness.lease.held
        lapse(clock)
        assert NAME not in await listed_now(c)
        rig.record()
        assert NAME not in await listed_now(c)
        result = await c.call()
        harness._lease_turn()
    assert result["isError"]
    assert "is offered" in said(result)
    assert not harness.lease.held
    assert puts(rig) == 0


async def test_a_call_that_reaches_the_gate_after_the_end_is_told_why(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    real = rig.previews.typed

    def then_lapse(call: Any) -> Any:
        lapse(clock)
        return real(call)

    monkeypatch.setattr(rig.previews, "typed", then_lapse)
    async with running(rig) as c:
        result = await c.call()
    assert ENDED_AT_LIMIT in said(result)
    assert refusals(rig) == [("refused", "gate")]


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_stdio_lists_the_same_with_a_limit_running_or_over(
    tmp_path: Path, clock: Clock, mode: str
) -> None:
    plain = make_setup(tmp_path, {"instances": [ARR]})
    async with Client(plain.service.server, mode=mode) as c:
        before = (await c.list_tools()).model_dump_json()
    (tmp_path / "b").mkdir()
    setup = make_setup(tmp_path / "b", {"instances": [ARR], "writes": limited(clock.now + HOUR)})
    async with Client(setup.service.server, mode=mode) as c:
        assert (await c.list_tools()).model_dump_json() == before
        lapse(clock)
        assert (await c.list_tools()).model_dump_json() == before
    assert setup.service.change_log is None


# --- the one record ------------------------------------------------------------------------------


def another(rig: Rig) -> ChangeLog:
    """The record of changes of a second server process over the same data folder."""
    service = McpService(
        runtime=rig.load(),
        kinds=KINDS,
        db=Database(rig.data_dir / "mcparr.db"),
        health=Health(),
        writes_enabled=True,
    )
    assert service.change_log is not None
    return service.change_log


async def test_the_server_records_the_end_once_and_tells_the_clients(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    monkeypatch.setattr(cli, "LIMIT_LOOK_SECONDS", 0.001)
    told = []

    async def notify() -> None:
        told.append(len(settings_rows(rig)))

    monkeypatch.setattr(rig.service, "notify_tools_changed", notify)
    before = len(settings_rows(rig))
    async with anyio.create_task_group() as group:
        group.start_soon(cli._watch_limit_forever, rig.service, tmp_path)
        await anyio.sleep(0.05)
        assert len(settings_rows(rig)) == before
        assert told == []
        lapse(clock)
        with anyio.fail_after(10):
            while not told:
                await anyio.sleep(0.005)
        await anyio.sleep(0.05)
        group.cancel_scope.cancel()
    assert told == [before + 1]
    assert settings_rows(rig)[before:] == [
        ("writes.enabled: on -> off at its time limit", "source: time limit", None)
    ]
    # Another process on the data folder, and one started after the end.
    other = another(rig)
    assert other.record(rig.load().writes)
    assert other.holds(rig.load().writes)
    assert len(settings_rows(rig)) == before + 1
    # The file is left as it was.
    assert "enabled: true" in (tmp_path / "config.yaml").read_text()


def test_two_processes_that_saw_it_running_record_one_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    writes = rig.service.runtime.writes
    other = another(rig)
    assert other.record(writes)
    before = len(settings_rows(rig))
    lapse(clock)
    log = rig.service.change_log
    assert log is not None
    assert log.record_end(writes, lambda: True)
    # Done: it is not written, nor read for, again.
    assert not log.record_end(writes, lambda: True)
    other.record_end(writes, lambda: True)
    assert other.holds(writes)
    assert len(settings_rows(rig)) == before + 1


def test_a_restart_past_the_end_records_it_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    before = len(settings_rows(rig))
    lapse(clock)
    for _ in range(2):
        assert another(rig).record(rig.load().writes)
    assert [d for _, d, _ in settings_rows(rig)[before:]] == ["source: time limit"]


def test_a_held_value_in_the_words_of_the_end_does_not_hide_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = Rig(
        tmp_path,
        monkeypatch,
        config=document(limited(clock.now + HOUR)),
        other_key="time limit",
    )
    lapse(clock)
    rig.record()
    assert settings_rows(rig)[-1][0] == "writes.enabled: on -> off at its time limit"


async def test_the_server_process_looks_for_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    port = _free_port()
    _write_server(tmp_path, port)
    config = yaml.safe_load((tmp_path / "config.yaml").read_text())
    config["writes"] = {"enabled": True, "enabled_until": stamp(clock.now + HOUR)}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config))
    monkeypatch.setattr(cli, "LIMIT_LOOK_SECONDS", 0.005)
    monkeypatch.setattr(cli, "Server", _Captured)
    monkeypatch.setattr(_Captured, "instances", [])
    stop = anyio.Event()

    def plans() -> list[str]:
        rows = Journal(Database(tmp_path / "mcparr.db")).rows()
        return [str(r["plan"]) for r in rows if r["event"] == "config"]

    async with anyio.create_task_group() as group:
        group.start_soon(
            functools.partial(cli.serve_http, tmp_path, kinds=KINDS, env={}, stop=stop)
        )
        with anyio.fail_after(30):
            while not _Captured.instances or not _Captured.instances[0].started:
                await anyio.sleep(0.01)
            assert len(plans()) == 1
            lapse(clock)
            while len(plans()) == 1:
                await anyio.sleep(0.01)
        stop.set()
    assert plans()[1] == "writes.enabled: on -> off at its time limit"


def test_a_process_behind_a_newer_save_records_no_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    old = rig.service.runtime.writes
    other = another(rig)
    rig.write(document(limited(clock.now + 4 * HOUR)))
    assert other.record(rig.load().writes)
    before = settings_rows(rig)
    lapse(clock)
    log = rig.service.change_log
    assert log is not None
    assert not log.record_end(old, lambda: True)
    assert settings_rows(rig) == before


def test_a_file_that_moved_on_records_no_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    before = settings_rows(rig)
    lapse(clock)
    log = rig.service.change_log
    assert log is not None
    assert not log.record_end(rig.service.runtime.writes, lambda: False)
    assert settings_rows(rig) == before


# --- a person's question -------------------------------------------------------------------------


async def test_a_yes_after_the_end_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = person_rig_of(tmp_path, monkeypatch, clock)
    person = Hanging()
    results: list[types.CallToolResult] = []
    async with serving(rig) as s, s.client(person) as client:

        async def call() -> None:
            results.append(await s.ask(client))

        async with anyio.create_task_group() as group:
            group.start_soon(call)
            await person.arrived.wait()
            lapse(clock)
            person.answer()
    assert ENDED_AT_LIMIT in person_said(results[0])
    assert "pause" not in person_said(results[0])
    assert activity_reasons(rig) == [reasons.SWITCHED_OFF]
    assert puts(rig) == 0
    assert refusals(rig) == [("refused", "voided")]


async def test_the_end_before_the_question_asks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = person_rig_of(tmp_path, monkeypatch, clock)
    person = Hanging()
    async with serving(rig) as s, s.client(person) as client:
        real = s.harness.person._question

        def then_lapse(*args: Any) -> str:
            lapse(clock)
            return str(real(*args))

        monkeypatch.setattr(s.harness.person, "_question", then_lapse)
        result = await s.ask(client)
    assert ENDED_AT_LIMIT in person_said(result)
    assert person.asked == []
    assert puts(rig) == 0
    assert refusals(rig) == [("refused", "gate")]


@pytest.mark.parametrize("then", ["nothing", "recorded", "turned on again", "reloaded", "edited"])
async def test_a_second_call_with_a_yes_after_the_end_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, then: str
) -> None:
    rig = person_rig_of(tmp_path, monkeypatch, clock)
    async with serving(rig) as s, legs(s) as client:
        state = await client.ask()
        if then == "edited":
            # The file now holds a time that has passed; the old one has not.
            past = limited(clock.now - 1, person_document()["writes"])
            rig.reload(person_document(past))
        else:
            lapse(clock)
        if then == "recorded":
            rig.record()
        if then in ("turned on again", "reloaded"):
            until = clock.now + HOUR if then == "turned on again" else clock.now - 1
            rig.reload(person_document(limited(until, person_document()["writes"])))
        result = await client.reply(state)
        again = await client.reply(state)
    assert ENDED_AT_LIMIT in person_said(result), person_said(result)
    assert ENDED_AT_LIMIT in person_said(again)
    assert set(activity_reasons(rig)[-2:]) == {reasons.SWITCHED_OFF}
    assert puts(rig) == 0
    assert refusals(rig) == [("refused", "voided")]


# --- the interface -------------------------------------------------------------------------------


def site(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock) -> Rig:
    return Rig(tmp_path, monkeypatch, config=document({**SWITCHES, "enabled": False}))


def workspace(rig: Rig) -> inst.Workspace:
    raw = inst.read_config_bytes(rig.data_dir)
    return inst.Workspace(
        raw=raw,
        config=inst.parse_bytes(raw, KINDS, tool_names(KINDS)),
        credentials=open_credential_file(rig.data_dir, create=False),
        kinds=KINDS,
        tools=tool_names(KINDS),
        env=rig.env,
        db=rig.db,
        data_dir=rig.data_dir,
    )


def actions_of(rig: Rig) -> Any:
    return rig.service.actions.actions


def save(rig: Rig, patch: dict[str, Any]) -> None:
    ws = workspace(rig)
    config = plan_writes(ws, plan_patch(ws, patch, actions_of(rig)), actions_of(rig))
    assert rig.service.change_log is not None
    assert save_writes(ws, config, actions_of(rig), rig.service.change_log, actor="admin")
    rig.service.use(rig.load())


def view(rig: Rig) -> dict[str, Any]:
    assert rig.service.change_log is not None
    return page_view(
        workspace(rig),
        actions_of(rig),
        rig.service.change_log,
        journal=rig.service.journal,
        running=None,
        token_levels=None,
    )


def written(rig: Rig) -> Any:
    return cast(dict[str, Any], yamlstrict.load((rig.data_dir / "config.yaml").read_text()))[
        "writes"
    ]


def switch(rig: Rig) -> tuple[Any, ...]:
    found = view(rig)
    keys = ("enabled", "enabled_until", "seconds_left", "time_limit_ended")
    return tuple(found[key] for key in keys)


@pytest.mark.parametrize("duration", [3600, 14400, 86400])
def test_turning_on_for_a_duration_sets_the_end_from_the_servers_clock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, duration: int
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    save(rig, {"enabled": True, "duration": duration})
    end = clock.now + duration
    assert written(rig)["enabled_until"] == stamp(end)
    enabled, until, left, ended = switch(rig)
    assert (enabled, until, ended) == (True, stamp(end), False)
    assert left == duration
    clock.now += 60
    assert switch(rig)[2] == duration - 60
    plan = settings_rows(rig)[-1][0]
    assert f"writes.enabled_until: not set -> {write_settings.shown_time(end)}" in plan


def test_a_save_beside_the_switch_leaves_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    save(rig, {"enabled": True, "duration": 3600})
    end = written(rig)["enabled_until"]
    clock.now += 600
    save(rig, {"limits": {"preview_minutes": 7}})
    assert written(rig)["enabled_until"] == end
    # As a page without durations sends it: a limit that runs is not dropped.
    save(rig, {"enabled": True})
    assert written(rig)["enabled_until"] == end
    save(rig, {"enabled": True, "duration": None})
    assert "enabled_until" not in written(rig)
    assert switch(rig) == (True, None, None, False)


@pytest.mark.parametrize("beside", [{"enabled": True, "from_later": 1}, {"enabled": False}])
def test_turning_on_with_no_duration_keeps_an_end_still_to_come(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, beside: dict[str, Any]
) -> None:
    """A key this version does not know, or the switch itself, keeps changes off: the end is no
    less wanted for that."""
    rig = site(tmp_path, monkeypatch, clock)
    end = stamp(clock.now + HOUR)
    text = yaml.safe_dump(document({**SWITCHES, "enabled_until": end, **beside}))
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    rig.service.use(rig.load())
    assert not rig.service.runtime.writes.enabled
    save(rig, {"enabled": True})
    assert written(rig)["enabled_until"] == end


def test_an_end_the_file_holds_is_said_where_nothing_runs_to_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """A key this version does not know keeps changes off. The page is still given the end, so
    that "no limit" is a choice that takes it away, and no seconds to count."""
    rig = site(tmp_path, monkeypatch, clock)
    end = stamp(clock.now + HOUR)
    text = yaml.safe_dump(document({**SWITCHES, "enabled_until": end, "from_later": 1}))
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    rig.service.use(rig.load())
    assert not rig.service.runtime.writes.enabled
    assert switch(rig) == (True, end, None, False)
    save(rig, {"enabled": True, "duration": None})
    assert "enabled_until" not in written(rig)
    assert switch(rig) == (True, None, None, False)


def test_a_time_written_unquoted_survives_a_save(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    end = datetime.fromtimestamp(clock.now + HOUR, UTC)
    document_text = yaml.safe_dump(document({**SWITCHES, "enabled_until": end}))
    (tmp_path / "config.yaml").write_text(document_text, encoding="utf-8")
    rig.service.use(rig.load())
    assert rig.service.runtime.writes.until == end.timestamp()
    save(rig, {"limits": {"preview_minutes": 7}})
    assert rig.service.runtime.writes.until == end.timestamp()
    assert switch(rig)[:2] == (True, stamp(end.timestamp()))


def test_a_save_after_the_end_turns_nothing_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    save(rig, {"enabled": True, "duration": 3600})
    end = written(rig)["enabled_until"]
    lapse(clock)
    assert switch(rig)[0] is False
    assert switch(rig)[3] is True
    save(rig, {"limits": {"preview_minutes": 7}})
    assert written(rig)["enabled_until"] == end
    assert not rig.service.runtime.writes.enabled
    rows = [r for r in settings_rows(rig) if "time limit" in r[0]]
    assert [(r[1], r[2]) for r in rows] == [("source: time limit", None)]


@pytest.mark.parametrize("patch", [{"enabled": True}, {"enabled": True, "duration": 3600}])
def test_turning_on_again_after_the_end_works(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, patch: dict[str, Any]
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    save(rig, {"enabled": True, "duration": 3600})
    lapse(clock)
    save(rig, patch)
    assert rig.service.runtime.writes.enabled
    assert switch(rig)[0] is True
    assert switch(rig)[3] is False
    assert ("enabled_until" in written(rig)) == ("duration" in patch)


def test_a_new_save_starts_anew_where_the_clock_was_set_back(clock: Clock) -> None:
    end = write_settings.new_end(HOUR)
    lapse(clock)
    assert of({"enabled": True, "enabled_until": end}).ended
    clock.now -= HOUR
    assert write_settings.new_end(HOUR) == end
    assert of({"enabled": True, "enabled_until": end}).enabled


def test_turning_off_removes_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    save(rig, {"enabled": True, "duration": 3600})
    save(rig, {"enabled": False})
    assert written(rig)["enabled"] is False
    assert "enabled_until" not in written(rig)
    assert switch(rig) == (False, None, None, False)


@pytest.mark.parametrize(
    "patch",
    [
        {"enabled": True, "duration": 1},
        {"enabled": True, "duration": 3601},
        {"enabled": True, "duration": "3600"},
        {"enabled": True, "duration": 3600.0},
        {"enabled": True, "duration": True},
        {"enabled": False, "duration": 3600},
        {"duration": 3600},
        {"duration": None},
        {"enabled": True, "enabled_until": "2099-01-01T00:00:00Z"},
    ],
)
def test_a_duration_outside_the_list_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, patch: dict[str, Any]
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    with pytest.raises(InstanceError):
        plan_patch(workspace(rig), patch, actions_of(rig))


def test_an_unreadable_end_reads_as_off_and_can_be_replaced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document({**SWITCHES, "enabled_until": "soon"}))
    found = view(rig)
    assert found["enabled"] is False
    assert found["enabled_until"] is None
    assert any(p.startswith("writes.enabled_until") for p in found["problems"])
    save(rig, {"enabled": True})
    assert rig.service.runtime.writes.enabled


def test_the_instance_switches_stay_after_the_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    lapse(clock)
    (instance,) = [i for i in view(rig)["instances"] if i["name"] == INSTANCE]
    assert instance["classes"] == {"local": True}
    assert [a["on"] for a in instance["actions"] if a["name"] == NAME] == [True]
    assert TIME_LIMIT.startswith(ENDED_AT_LIMIT)
    assert not re.search(r"\.\.", TIME_LIMIT)


@pytest.mark.parametrize("case", DELEGABLE, ids=lambda case: case.tool)
async def test_each_arr_action_is_held_to_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, case: Case
) -> None:
    """Bulk changes, tags and profiles go through the same gate."""
    writes = switches(writes={"enabled_until": stamp(clock.now + HOUR)})
    rig = ArrRig(tmp_path, monkeypatch, writes=writes)
    async with rig.running() as c:
        preview = await c.call(case.arguments, name=case.tool)
        sent = {**case.arguments, "confirm_token": code_of(preview)}
        lapse(clock)
        done = await c.call(sent, name=case.tool)
    assert ENDED_AT_LIMIT in said(done), said(done)
    assert rig.apps[case.kind].writes == []
    assert [(r["event"], r["detail"]) for r in rig.rows()] == [("refused", "voided")]


# --- the ends of what a time can be --------------------------------------------------------------

UNTIL_WRITTEN = [
    # written in config.yaml, shown to a person or None where it is unreadable, over already
    ("'9999-12-31T23:59:59.999999Z'", "9999-12-31 23:59:59", False),
    ("9999-12-31T23:59:59.999999Z", "9999-12-31 23:59:59", False),
    ("9999-12-31 23:59:59.999999999+00:00", "9999-12-31 23:59:59", False),
    ("'9999-12-31T23:59:59Z'", "9999-12-31 23:59:59", False),
    ("'2099-01-01T00:00:00.999999Z'", "2099-01-01 00:00:00", False),
    ("'1969-12-31T23:59:59.5Z'", "1969-12-31 23:59:59", True),
    ("1969-07-01 00:00:00Z", "1969-07-01 00:00:00", True),
    ("'0001-01-01T00:00:00Z'", "0001-01-01 00:00:00", True),
    ("0001-01-01T00:00:00.000001Z", "0001-01-01 00:00:00", True),
    ("'0000-01-01T00:00:00Z'", None, False),
    ("'10000-01-01T00:00:00Z'", None, False),
    ("'9999-12-31T24:00:00Z'", None, False),
    ("0001-01-01T00:00:00+01:00", None, False),
    ("9999-12-31T23:59:59-01:00", None, False),
    ("9999-12-31", None, False),
]


def with_until(config: dict[str, Any], written_as: str) -> str:
    """``config`` as YAML, with the end of the limit written as given."""
    config = {**config, "writes": {**config["writes"], "enabled_until": "HERE"}}
    text = yaml.safe_dump(config)
    assert text.count("HERE") == 1
    return text.replace("HERE", written_as)


@pytest.mark.parametrize(("written_as", "shown", "over"), UNTIL_WRITTEN)
def test_an_end_at_an_edge_is_read_and_shown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    written_as: str,
    shown: str | None,
    over: bool,
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    text = with_until(document(SWITCHES), written_as)
    (tmp_path / "config.yaml").write_text(text, encoding="utf-8")
    settings = of(yamlstrict.load(text)["writes"])  # type: ignore[index]
    rig.service.use(rig.load())
    rig.record()
    policy = settings.policy()
    found = view(rig)
    assert settings.enabled == (shown is not None and not over)
    assert found["enabled"] == settings.enabled
    if shown is None:
        assert [p.split(":")[0] for p in settings.problems] == ["writes.enabled_until"]
        assert "writes.enabled_until" not in policy
        assert found["enabled_until"] is None
    else:
        assert not settings.problems
        assert policy["writes.enabled_until"] == f"{shown} UTC"
        assert found["enabled_until"] == shown.replace(" ", "T") + "Z"
        assert found["time_limit_ended"] is over


@pytest.mark.parametrize(
    "written_as", [row[0] for row in UNTIL_WRITTEN if row[0] != "'9999-12-31T24:00:00Z'"]
)
async def test_the_server_starts_with_an_end_at_an_edge(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, written_as: str
) -> None:
    port = _free_port()
    _write_server(tmp_path, port)
    config = yaml.safe_load((tmp_path / "config.yaml").read_text())
    config["writes"] = {"enabled": True}
    (tmp_path / "config.yaml").write_text(with_until(config, written_as), encoding="utf-8")
    monkeypatch.setattr(cli, "Server", _Captured)
    monkeypatch.setattr(_Captured, "instances", [])
    stop = anyio.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(
            functools.partial(cli.serve_http, tmp_path, kinds=KINDS, env={}, stop=stop)
        )
        with anyio.fail_after(30):
            while not _Captured.instances or not _Captured.instances[0].started:
                await anyio.sleep(0.01)
        stop.set()


def test_an_end_that_cannot_be_shown_is_unreadable(monkeypatch: pytest.MonkeyPatch) -> None:
    """As where a system gives no date for a time before 1970."""

    def no_date(until: float) -> str:
        raise OSError("no such date here")

    monkeypatch.setattr(write_settings, "shown_time", no_date)
    settings = of({**SWITCHES, "enabled_until": "1969-01-01T00:00:00Z"})
    assert not settings.enabled
    assert settings.until is None
    assert [p.split(":")[0] for p in settings.problems] == ["writes.enabled_until"]


# --- what is recorded by whom --------------------------------------------------------------------


def test_the_end_has_a_row_of_its_own(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    before = len(settings_rows(rig))
    end = clock.now + HOUR
    lapse(clock)
    rig.reload(document(limited(end, {**SWITCHES, "instances": {}})))
    ended, edited = settings_rows(rig)[before:]
    assert ended == ("writes.enabled: on -> off at its time limit", "source: time limit", None)
    assert f"writes.instances.{INSTANCE}." in edited[0]
    assert edited[1:] == ("source: file", None)


def action_off(clock: Clock) -> dict[str, Any]:
    """The rig's settings with its action switched off, and the same end."""
    return document(limited(clock.now + HOUR, {**SWITCHES, "instances": {}}))


@pytest.mark.parametrize("who", ["the one that saved", "the other, once it has read the file"])
def test_a_process_that_is_behind_records_no_change_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, who: str
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    log = rig.service.change_log
    assert log is not None
    stale = rig.service.runtime.writes
    other = another(rig)
    assert other.record(stale)
    rig.reload(action_off(clock))
    before = settings_rows(rig)
    assert f"writes.instances.{INSTANCE}." in before[-1][0]
    lapse(clock)
    assert not other.record_end(stale, lambda: True)
    assert settings_rows(rig) == before
    new = rig.load().writes
    if who == "the one that saved":
        assert log.record_end(new, lambda: True)
    else:
        assert other.record(new)
        assert other.record_end(new, lambda: True) is False
    log.record_end(new, lambda: True)
    assert settings_rows(rig)[len(before) :] == [
        ("writes.enabled: on -> off at its time limit", "source: time limit", None)
    ]


def test_a_process_that_read_the_save_records_its_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    other = another(rig)
    assert other.record(rig.service.runtime.writes)
    rig.reload(action_off(clock))
    new = rig.load().writes
    assert other.record(new)
    before = len(settings_rows(rig))
    lapse(clock)
    assert other.record_end(new, lambda: True)
    assert len(settings_rows(rig)) == before + 1


# --- the end between the row and the request ------------------------------------------------------


async def test_the_end_right_before_the_send_starts_no_pause(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    """Three times, as often as pauses a tool; then the same target is changed."""
    rig = rig_of(tmp_path, monkeypatch, clock)
    real = rig.service.journal.append_sending
    stopping = True

    def then_lapse(*args: Any, **kwargs: Any) -> int:
        epoch = real(*args, **kwargs)
        if stopping:
            lapse(clock)
        return epoch

    monkeypatch.setattr(rig.service.journal, "append_sending", then_lapse)
    async with running(rig) as c:
        for _ in range(FAILURES):
            result = await c.call(confirmed(await previewed(c)))
            assert f"Nothing was sent: {ENDED_AT_LIMIT}" in said(result), said(result)
            assert rig.db.recent_activity()[0].reason == reasons.SWITCHED_OFF
            rig.reload(document(limited(clock.now + HOUR)))
        stopping = False
        result = await c.call(confirmed(await previewed(c)))
    assert "The change was made." in said(result), said(result)
    assert puts(rig) == 1


@pytest.mark.parametrize(
    ("event", "outcome", "detail", "stopped"),
    [
        ("settled", "failed", NOT_SENT_AT_LIMIT, True),
        ("settled", "failed", f"{NOT_SENT_AT_LIMIT}; more that was read", True),
        ("settled", "failed", "not sent: MCParr's settings changed", False),
        ("settled", "failed", "the app refused the change", False),
        ("settled", "failed", None, False),
        ("settled", "drift", NOT_SENT_AT_LIMIT, False),
        ("reconciled", "failed", NOT_SENT_AT_LIMIT, False),
    ],
)
def test_only_an_end_stopped_at_the_limit_is_no_failure(
    event: str, outcome: str, detail: str | None, stopped: bool
) -> None:
    row = limits._Row(1, 0.0, "a", event, outcome, "t", "tool", "local", "x", detail)
    assert limits._stopped_at_the_limit(row) is stopped
    assert limits._is_failure(row) is not stopped


def test_turning_off_after_the_end_removes_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = site(tmp_path, monkeypatch, clock)
    save(rig, {"enabled": True, "duration": 3600})
    lapse(clock)
    save(rig, {"enabled": False})
    assert written(rig)["enabled"] is False
    assert "enabled_until" not in written(rig)
    assert switch(rig) == (False, None, None, False)


# --- a mistake in the file, and a journal that is not read ----------------------------------------


def reloader_of(rig: Rig) -> Reloader:
    return Reloader(rig.service.runtime, rig.load, rig.service.use, rig.health)


@pytest.mark.parametrize(
    "written_as",
    [
        "2027-02-30T18:00:00Z",
        "2027-13-01T18:00:00Z",
        "2027-01-31T24:00:00Z",
        "2027-01-31T23:59:60Z",
        "0000-01-01T00:00:00Z",
    ],
)
def test_an_impossible_time_refuses_the_file_without_quotes_and_the_switch_with_them(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock, written_as: str
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(SWITCHES))
    reloader = reloader_of(rig)
    path = tmp_path / "config.yaml"
    path.write_text(with_until(document(SWITCHES), written_as), encoding="utf-8")
    # A start reads the file with the same call, and a running server keeps what it had.
    with pytest.raises(ConfigError, match="YAML"):
        rig.load()
    assert not reloader.check()
    assert rig.service.runtime.writes.enabled
    path.write_text(with_until(document(SWITCHES), f"'{written_as}'"), encoding="utf-8")
    assert reloader.check()
    writes = rig.service.runtime.writes
    assert not writes.enabled
    assert [p.split(":")[0] for p in writes.problems] == ["writes.enabled_until"]


async def test_a_journal_that_is_not_read_at_the_end_is_tried_again(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    clock: Clock,
    caplog: pytest.LogCaptureFixture,
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    monkeypatch.setattr(cli, "LIMIT_LOOK_SECONDS", 0.001)
    monkeypatch.setattr(cli, "CHANGE_RETRY_SECONDS", 0.001)
    log = rig.service.change_log
    assert log is not None
    real = log._db.writes_snapshot
    failing = True
    reads = []

    def snapshot(**kwargs: Any) -> str | None:
        reads.append(1)
        if failing:
            raise DatabaseError("not read")
        return real(**kwargs)

    monkeypatch.setattr(log._db, "writes_snapshot", snapshot)
    told = []

    async def notify() -> None:
        told.append(1)

    monkeypatch.setattr(rig.service, "notify_tools_changed", notify)
    before = len(settings_rows(rig))
    lapse(clock)
    assert not log.record_end(rig.service.runtime.writes, lambda: True)
    async with anyio.create_task_group() as group:
        group.start_soon(cli._watch_limit_forever, rig.service, tmp_path)
        # As the server runs it: a try that the journal answered halfway leaves the record
        # waiting, and only this writes it then.
        group.start_soon(cli._retry_changes_forever, rig.service)
        with anyio.fail_after(10):
            while not told or len(reads) < 8:
                await anyio.sleep(0.005)
            assert len(settings_rows(rig)) == before
            failing = False
            while len(settings_rows(rig)) == before:
                await anyio.sleep(0.005)
        group.cancel_scope.cancel()
    # Once for the end of the limit, and once more where the waiting record wrote the row.
    assert told
    assert "was not looked at" not in caplog.text
    assert len(settings_rows(rig)) == before + 1


def test_a_record_of_the_end_that_waits_after_one_failed_read_is_written_by_the_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, clock: Clock
) -> None:
    rig = rig_of(tmp_path, monkeypatch, clock)
    log = rig.service.change_log
    assert log is not None
    real = log._db.writes_snapshot
    failures = [DatabaseError("not read")]

    def snapshot(**kwargs: Any) -> str | None:
        if failures:
            raise failures.pop()
        return real(**kwargs)

    monkeypatch.setattr(log._db, "writes_snapshot", snapshot)
    before = len(settings_rows(rig))
    lapse(clock)
    writes = rig.service.runtime.writes
    assert not log.record_end(writes, lambda: True)
    assert not failures
    assert log.pending
    assert not log.record_end(writes, lambda: True)
    assert len(settings_rows(rig)) == before
    assert log.retry()
    assert not log.pending
    assert len(settings_rows(rig)) == before + 1
