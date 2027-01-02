"""The writer lease and the settler in a running server: started, stopped, and what neither an
installation with no action switched on nor any caller without one can tell of them."""

from __future__ import annotations

import contextlib
import logging
import socket
import sqlite3
import subprocess
import sys
import threading
import time
from collections.abc import AsyncIterator, Callable, Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import anyio
import anyio.to_thread
import pytest
import yaml
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client
from test_http import INITIALIZE
from test_service import ARR, make_setup

from mcparr import cli
from mcparr.applog import (
    BRIEF_WRITE_SECONDS,
    DatabaseLogHandler,
    brief_writes,
    configure_logging,
)
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.service import McpService
from mcparr.stop import ANSWERS_SECONDS, BUDGET_SECONDS, GRACE_SECONDS
from mcparr.tokens import make_token
from mcparr.web.writes import running_state
from mcparr.writes import journal as journal_module
from mcparr.writes import lease as lease_module
from mcparr.writes.classes import ActionClass, Confirmer, PersonReason
from mcparr.writes.harness import (
    BUSY_AFTER_SECONDS,
    BUSY_MESSAGE,
    DATABASE_BUSY,
    DATABASE_WAS_BUSY,
    HEALTH_BUSY,
    HEALTH_LEASE,
    HEALTH_PENDING,
    HEALTH_RESTORED,
    HELD_ELSEWHERE,
    LAST_RETRY_SECONDS,
    LEASE_MESSAGE,
    PENDING_MESSAGE,
    RESTORED_MESSAGE,
    STANDBY_MESSAGE,
    TAKEOVER_WAIT_SECONDS,
    Harness,
)
from mcparr.writes.journal import (
    HEAD_FILE,
    KEY_FILE,
    SETTLE_GIVE_UP_SECONDS,
    Code,
    Journal,
    Refused,
    Settler,
    new_attempt,
)
from mcparr.writes.lease import RELEASE_BUSY_SECONDS, RENEW_BUSY_SECONDS, Lease
from mcparr.writes.limits import Caps, LimitSettings
from writes.action_fixtures import action, register
from writes.journal_rig import ENTRY, Clock
from writes.test_tier_http import LOCAL, Server, ask, message, names
from writes.test_writes_changes import SWITCHES, config

pytestmark = pytest.mark.anyio

ON: dict[str, Any] = {"enabled": True}


@pytest.fixture
def registered(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, action())


def harness_of(service: McpService) -> Harness:
    assert service.harness is not None
    return service.harness


def recorded(service: McpService) -> None:
    assert service.change_log is not None
    assert service.change_log.record(service.runtime.writes)


def server_of(data_dir: Path, writes: object = SWITCHES, **more: Any) -> Server:
    """A server whose settings are in the journal and which has not asked for the lease."""
    data_dir.mkdir(exist_ok=True)
    server = Server(data_dir, config(writes, **more), lease=False)
    recorded(server.service)
    return server


def lease_row(db: Database) -> tuple[str, int, float] | None:
    with db.reading() as conn:
        row = conn.execute("SELECT holder, epoch, expires FROM writes_lease").fetchone()
    return None if row is None else (str(row[0]), int(row[1]), float(row[2]))


def message_of(service: McpService, key: str) -> str | None:
    found = [m.message for m in service._health.messages() if m.key == key]
    return found[0] if found else None


def severity_of(service: McpService, key: str) -> Severity | None:
    return next((m.severity for m in service._health.messages() if m.key == key), None)


async def until(condition: Callable[[], object]) -> None:
    with anyio.fail_after(10):
        while not condition():
            await anyio.sleep(0.005)


async def turns(harness: Harness, count: int = 3) -> None:
    """Wait for ``count`` turns of the lease loop to begin and end."""
    seen = 0
    real = harness._tell_lease

    def counting(wanted: bool) -> None:
        nonlocal seen
        real(wanted)
        seen += 1

    harness._tell_lease = counting  # type: ignore[method-assign]
    try:
        await until(lambda: seen >= count)
    finally:
        del harness._tell_lease


@contextlib.asynccontextmanager
async def running(service: McpService) -> AsyncIterator[Harness]:
    harness = harness_of(service)
    harness.lease.renew_every = 0.01
    harness.settle_every = 0.01
    async with anyio.create_task_group() as group:
        service.run_action_tasks(group)
        try:
            yield harness
        finally:
            with anyio.fail_after(10):
                await service.close_actions()
            group.cancel_scope.cancel()


def told(monkeypatch: pytest.MonkeyPatch, service: McpService) -> list[bool]:
    """Whether the lease was held at each notice that the tool list changed."""
    seen: list[bool] = []

    async def notify() -> None:
        seen.append(harness_of(service).lease.held)

    monkeypatch.setattr(service, "notify_tools_changed", notify)
    return seen


# --- what a caller sees ---------------------------------------------------------------------------

MODERN = "2026-07-28"


async def wire(server: Server, who: str, era: str) -> tuple[bytes, bytes]:
    """The bytes of the greeting (``initialize`` or ``server/discover``) and of ``tools/list``."""
    async with server.app.lifespan(), server.client() as c:
        headers = server.headers(who)
        if era == "handshake":
            greeting = await c.post("/mcp", json=INITIALIZE, headers=headers)
            headers["mcp-session-id"] = greeting.headers["mcp-session-id"]
            initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            await c.post("/mcp", json=initialized, headers=headers)
            listed = await ask(c, headers, "tools/list")
        else:
            meta = {
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }
            headers["mcp-protocol-version"] = MODERN
            greeting = await ask(
                c, {**headers, "mcp-method": "server/discover"}, "server/discover", _meta=meta
            )
            listed = await ask(c, {**headers, "mcp-method": "tools/list"}, "tools/list", _meta=meta)
    assert (greeting.status_code, listed.status_code) == (200, 200)
    assert b'"instructions"' in greeting.content
    assert b'"stack_health"' in listed.content
    return greeting.content, listed.content


async def today(tmp_path: Path, who: str, era: str, **more: Any) -> tuple[bytes, bytes]:
    """What a server with no part for changes at all answers: 0.6.3's."""
    data_dir = tmp_path / "today"
    data_dir.mkdir()
    server = Server(data_dir, config(**more), writes_enabled=False)
    server.values["plain"] = make_token(data_dir, "plain")
    return await wire(server, who, era)


ENABLED_TOOLS: dict[str, Any] = {"tools": {"default": "enabled"}}
# Each: who asks, the writes section, more of the config, and who holds the lease.
CALLERS: dict[str, tuple[str, object, dict[str, Any], str]] = {
    "a default install": ("local", None, {}, "own"),
    "a token with no tier": ("plain", SWITCHES, {}, "own"),
    "a read token with everything on": ("read", SWITCHES, {}, "own"),
    "no lease yet": ("local", SWITCHES, {}, "none"),
    "a second server": ("local", SWITCHES, {}, "other"),
    "new tools on by default": ("destructive", None, ENABLED_TOOLS, "own"),
    "new tools on and the master switch": ("destructive", ON, ENABLED_TOOLS, "own"),
}


@pytest.mark.parametrize("era", ["handshake", "modern"])
@pytest.mark.parametrize("case", CALLERS)
async def test_these_callers_get_the_bytes_of_today(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str, era: str
) -> None:
    who, writes, more, holder = CALLERS[case]
    before = await today(tmp_path, who, era, **more)
    register(monkeypatch, action())
    server = server_of(tmp_path / "now", writes, **more)
    server.values["plain"] = make_token(server.data_dir, "plain")
    if holder == "other":
        assert Lease(server.setup.db, "another").acquire()
    async with running(server.service) if holder != "none" else contextlib.nullcontext():
        if holder != "none":
            await turns(harness_of(server.service))
        assert await wire(server, who, era) == before


@pytest.mark.parametrize("era", ["handshake", "modern"])
async def test_the_action_is_listed_once_the_lease_is_held(
    tmp_path: Path, registered: None, era: str
) -> None:
    """So that the bytes above are not equal only because nothing is ever listed."""
    server = server_of(tmp_path / "now")
    async with running(server.service) as harness:
        await until(lambda: harness.lease.held)
        greeting, listed = await wire(server, "local", era)
    assert LOCAL.encode() in listed
    assert LOCAL.encode() not in greeting


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_stdio_gets_today_and_has_no_harness(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    async def listed(service: McpService) -> str:
        async with Client(service.server, mode=mode) as c:
            return (await c.list_tools()).model_dump_json(by_alias=True)

    (tmp_path / "a").mkdir()
    before = await listed(make_setup(tmp_path / "a", config()).service)
    register(monkeypatch, action())
    (tmp_path / "b").mkdir()
    setup = make_setup(tmp_path / "b", config(SWITCHES))
    assert setup.service.harness is None
    async with anyio.create_task_group() as group:
        setup.service.run_action_tasks(group)
    await setup.service.close_actions()
    assert await listed(setup.service) == before
    assert lease_row(setup.db) is None


# --- what is listed -------------------------------------------------------------------------------


async def test_an_action_needs_the_lease_to_be_listed_or_known(
    tmp_path: Path, registered: None
) -> None:
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)

    async def answers() -> tuple[bool, str]:
        async with server.client() as c:
            headers = await server.session(c, "local")
            listed = names(await ask(c, headers, "tools/list"))
            code = {"confirm_token": "made-up-code"}
            called = await ask(c, headers, "tools/call", name=LOCAL, arguments=code)
        return LOCAL in listed, called.text

    async with server.app.lifespan():
        offered, answer = await answers()
        assert not offered
        assert "is offered" in answer
        assert harness.lease.acquire()
        offered, answer = await answers()
        assert offered
        assert "This preview is no longer valid." in answer
        harness.lease.release()
        assert (await answers())[0] is False
    assert server.setup.net.requests == []


async def test_an_action_on_a_torrent_is_listed_and_says_when_a_person_is_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch, action(targets_torrent=True))
    server = server_of(tmp_path / "s")
    assert harness_of(server.service).lease.acquire()
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, "destructive")
        found = message(await ask(c, headers, "tools/list"))["result"]["tools"]
        listed = {t["name"]: t for t in found}
        said = listed[LOCAL]["description"]
        assert "A person has to confirm a change when the torrent is on a private tracker" in said
        assert "Then there is no code" in said


# --- the lease ------------------------------------------------------------------------------------


def test_the_holder_of_the_lease_is_the_journals_process(tmp_path: Path, registered: None) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    assert harness_of(service).lease.holder == service.journal.process
    # So another server leaves alone the holder's change that has no end yet.
    assert harness_of(service).lease.acquire()
    wall = Clock(harness_of(service).lease._wall())
    harness_of(service).lease._wall = wall
    service.journal.append_sending(new_attempt(), ENTRY, harness_of(service).lease)
    wall.now += 301
    assert harness_of(service).lease.acquire()
    other = Journal(server.setup.db, process="another", wall=lambda: wall.now)
    assert other.recover() == 0


async def test_no_lease_row_where_changes_are_off(tmp_path: Path, registered: None) -> None:
    for name, writes in (("none", None), ("off", {**SWITCHES, "enabled": False})):
        server = server_of(tmp_path / name, writes)
        async with running(server.service) as harness:
            await turns(harness)
        assert lease_row(server.setup.db) is None
        assert message_of(server.service, HEALTH_LEASE) is None


async def test_the_lease_follows_the_master_switch(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    server = server_of(tmp_path / "s", None)
    service = server.service
    notices = told(monkeypatch, service)
    async with running(service) as harness:
        await turns(harness)
        assert notices == []
        server.setup.write(config(ON))
        service.use(server.setup.load())
        await until(lambda: notices == [True])
        server.setup.write(config())
        service.use(server.setup.load())
        await until(lambda: notices == [True, False])
        # Given up, not left to run out: another server takes it at once.
        assert Lease(server.setup.db, "another").acquire()


async def test_a_switch_turned_off_keeps_the_lease_while_a_change_is_on_its_way(
    tmp_path: Path, registered: None
) -> None:
    server = server_of(tmp_path / "s", ON)
    service = server.service
    async with running(service) as harness:
        await until(lambda: harness.lease.held)
        with harness.applying():
            assert harness.in_flight == 1
            server.setup.write(config())
            service.use(server.setup.load())
            await turns(harness)
            assert harness.lease.held
            assert not Lease(server.setup.db, "another").acquire()
        await until(lambda: not harness.lease.held)
    assert harness.in_flight == 0


def test_a_change_that_raised_is_no_longer_on_its_way(tmp_path: Path, registered: None) -> None:
    harness = harness_of(server_of(tmp_path / "s").service)
    with pytest.raises(RuntimeError), harness.applying():
        raise RuntimeError
    assert harness.in_flight == 0


async def test_a_second_server_says_it_cannot_and_takes_over_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    wall = Clock(harness.lease._wall())
    harness.lease._wall = wall
    first = Lease(server.setup.db, "another", wall=wall)
    assert first.acquire()
    notices = told(monkeypatch, service)
    async with running(service):
        await turns(harness)
        assert notices == []
        # A standby that waits as intended: information, and no warning.
        assert message_of(service, HEALTH_LEASE) == STANDBY_MESSAGE
        assert severity_of(service, HEALTH_LEASE) is Severity.INFO
        wall.now += 41
        await until(lambda: notices == [True])
        await turns(harness)
        assert message_of(service, HEALTH_LEASE) is None
    # The takeover is in the journal.
    assert "lease" in [row["event"] for row in service.journal.rows()]


@pytest.mark.parametrize("what", ["acquire", "release", "notify"])
async def test_an_error_does_not_end_the_lease_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None, what: str
) -> None:
    server = server_of(tmp_path / "s", ON)
    service = server.service
    harness = harness_of(service)
    failed = 0

    def fail(*args: Any) -> Any:
        nonlocal failed
        failed += 1
        raise RuntimeError("fake failure")

    async def fail_notice() -> None:
        fail()

    real_acquire, real_release = harness.lease.acquire, harness.lease.release
    if what == "acquire":
        monkeypatch.setattr(harness.lease, "acquire", fail)
    elif what == "notify":
        monkeypatch.setattr(service, "notify_tools_changed", fail_notice)
    async with running(service):
        if what == "release":
            await until(lambda: harness.lease.held)
            monkeypatch.setattr(harness.lease, "release", fail)
            server.setup.write(config())
            service.use(server.setup.load())
        await until(lambda: failed)
        if what == "acquire":
            await turns(harness)
            assert message_of(service, HEALTH_LEASE) == LEASE_MESSAGE
        monkeypatch.setattr(harness.lease, "acquire", real_acquire)
        monkeypatch.setattr(harness.lease, "release", real_release)
        server.setup.write(config(ON))
        service.use(server.setup.load())
        await turns(harness)
        assert harness.lease.held


async def test_a_lease_lost_and_won_again_between_two_turns_is_told(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    mono = Clock(harness.lease._monotonic())
    harness.lease._monotonic = mono
    real = harness.lease.acquire
    calls = 0

    def acquire() -> bool:
        nonlocal calls
        calls += 1
        if calls == 2:
            # The renewals before this one failed for longer than the lease counts itself in.
            mono.now += harness.lease.stale_after + 5
            assert not harness.lease.held
        return real()

    monkeypatch.setattr(harness.lease, "acquire", acquire)
    notices = told(monkeypatch, service)
    async with running(service):
        await until(lambda: calls >= 4)
    assert notices == [True, True]


def test_a_change_on_its_way_takes_no_lease_that_is_not_held(
    tmp_path: Path, registered: None
) -> None:
    server = server_of(tmp_path / "s", None)
    harness = harness_of(server.service)
    with harness.applying():
        harness._lease_turn()
    assert lease_row(server.setup.db) is None


def test_that_the_lease_is_not_held_is_logged_once_each_time(
    tmp_path: Path, registered: None, caplog: pytest.LogCaptureFixture
) -> None:
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    other = Lease(server.setup.db, "another")

    def warnings() -> int:
        return sum("does not hold the write lease" in r.getMessage() for r in caplog.records)

    assert other.acquire()
    for _ in range(3):
        harness._lease_turn()
    assert warnings() == 1
    other.release()
    harness._lease_turn()
    assert harness.lease.held
    harness.lease.release()
    assert other.acquire()
    for _ in range(3):
        harness._lease_turn()
    assert warnings() == 2


# --- the settler ----------------------------------------------------------------------------------


def sent(service: McpService) -> str:
    """A change recorded as about to be sent."""
    assert harness_of(service).lease.acquire()
    attempt = new_attempt()
    service.journal.append_sending(attempt, ENTRY, harness_of(service).lease)
    return attempt


def ends(service: McpService, attempt: str) -> list[object]:
    return [r["outcome"] for r in service.journal.rows(attempt) if r["event"] == "settled"]


@pytest.mark.parametrize("raising", [False, True])
async def test_an_end_that_could_not_be_written_is_written_later(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None, raising: bool
) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    attempt = sent(service)
    broken = True
    real = service.journal.settle

    def settle(*args: Any, **kwargs: Any) -> bool:
        if broken:
            raise Refused(Code.UNWRITABLE, "not sent: fake")
        return real(*args, **kwargs)

    monkeypatch.setattr(service.journal, "settle", settle)
    assert await harness.settler.settle(attempt, "applied") is False
    harness.tell_pending()
    assert message_of(service, HEALTH_PENDING) == PENDING_MESSAGE
    calls = 0
    real_retry = harness.settler.retry

    async def retry() -> None:
        nonlocal calls
        calls += 1
        if raising and calls == 1:
            raise RuntimeError("fake failure")
        await real_retry()

    monkeypatch.setattr(harness.settler, "retry", retry)
    async with running(service):
        await until(lambda: calls >= 2)
        assert message_of(service, HEALTH_PENDING) == PENDING_MESSAGE
        broken = False
        await until(lambda: message_of(service, HEALTH_PENDING) is None)
    assert ends(service, attempt) == ["applied"]


async def test_a_dropped_end_stays_told(tmp_path: Path, registered: None) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    attempt = sent(service)
    assert service.journal.settle(attempt, "applied")
    async with running(service):
        # The attempt has another end: this one is dropped.
        assert await harness.settler.settle(attempt, "failed") is False
        [found] = [m for m in service._health.messages() if m.key == HEALTH_PENDING]
        assert (found.message, found.severity) == (PENDING_MESSAGE, Severity.ERROR)
        await anyio.sleep(0.05)
        assert message_of(service, HEALTH_PENDING) == PENDING_MESSAGE
    assert ends(service, attempt) == ["applied"]


def test_the_health_messages_hold_no_number() -> None:
    for text in (LEASE_MESSAGE, PENDING_MESSAGE):
        assert not any(c.isdigit() for c in text)
        assert LOCAL not in text
        assert ARR["name"] not in text.split()


def test_the_settler_is_the_journals(tmp_path: Path, registered: None) -> None:
    harness = harness_of(server_of(tmp_path / "s").service)
    assert isinstance(harness.settler, Settler)
    assert harness.settle_every == 5.0 < SETTLE_GIVE_UP_SECONDS


# --- the end --------------------------------------------------------------------------------------


@pytest.mark.parametrize("in_flight", [False, True])
async def test_the_lease_is_free_at_once_only_with_nothing_on_its_way(
    tmp_path: Path, registered: None, in_flight: bool
) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    wall = Clock(harness.lease._wall())
    harness.lease._wall = wall
    second = Lease(server.setup.db, "another", wall=wall)
    with harness.applying() if in_flight else contextlib.nullcontext():
        async with running(service):
            await until(lambda: harness.lease.held)
    assert second.acquire() is not in_flight
    if in_flight:
        wall.now += harness.lease.ttl + harness.lease.margin - 1
        assert not second.acquire()
        wall.now += 1
        assert second.acquire()


async def test_the_lease_is_given_up_only_after_its_loop_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    """A renewal that is under way when the server closes must not take the lease back."""
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    under_way, go_on = threading.Event(), threading.Event()
    real = harness.lease.acquire

    def slow() -> bool:
        if harness.lease.held:
            under_way.set()
            assert go_on.wait(10)
        return real()

    monkeypatch.setattr(harness.lease, "acquire", slow)
    harness.lease.renew_every = 0.01
    async with anyio.create_task_group() as group:
        service.run_action_tasks(group)
        await anyio.to_thread.run_sync(under_way.wait, 10)
        with anyio.fail_after(10):
            async with anyio.create_task_group() as closing:
                closing.start_soon(service.close_actions)
                await anyio.sleep(0.05)
                go_on.set()
        group.cancel_scope.cancel()
    assert not harness.lease.held
    assert Lease(server.setup.db, "another").acquire()


async def test_once_a_stop_began_the_lease_is_neither_taken_nor_renewed(
    tmp_path: Path, registered: None
) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    async with running(service) as harness:
        await until(lambda: harness.lease.held)
        service.interrupt_calls()
        await anyio.sleep(0.05)
        row = lease_row(server.setup.db)
        await anyio.sleep(0.1)
        assert lease_row(server.setup.db) == row
    later = server_of(tmp_path / "t")
    later.service.interrupt_calls()
    async with running(later.service) as harness:
        await anyio.sleep(0.1)
        assert not harness.lease.held
    assert lease_row(later.setup.db) is None


async def test_nothing_starts_after_close(tmp_path: Path, registered: None) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    await service.close_actions()
    with anyio.fail_after(10):
        async with anyio.create_task_group() as group:
            service.run_action_tasks(group)
    assert lease_row(server.setup.db) is None


async def test_close_writes_what_waits_and_gives_the_lease_up_though_it_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    attempt = sent(service)
    real = service.journal.settle

    def refuse(*args: Any, **kwargs: Any) -> bool:
        raise Refused(Code.UNWRITABLE, "not sent: fake")

    monkeypatch.setattr(service.journal, "settle", refuse)
    assert await harness.settler.settle(attempt, "applied") is False
    monkeypatch.setattr(service.journal, "settle", real)
    await service.close_actions()
    assert ends(service, attempt) == ["applied"]
    assert not harness.lease.held

    async def fail() -> None:
        raise RuntimeError("fake failure")

    assert harness.lease.acquire()
    monkeypatch.setattr(harness.settler, "retry", fail)
    await service.close_actions()
    assert not harness.lease.held


@pytest.mark.parametrize("tasks", [False, True])
async def test_a_write_that_hangs_does_not_hold_the_lease_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None, tasks: bool
) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    harness.last_retry_seconds = 0.05
    attempt = sent(service)

    def refuse(*args: Any, **kwargs: Any) -> bool:
        raise Refused(Code.UNWRITABLE, "not sent: fake")

    monkeypatch.setattr(service.journal, "settle", refuse)
    assert await harness.settler.settle(attempt, "applied") is False
    second = sent(service)
    assert await harness.settler.settle(second, "applied") is False
    under_way, go_on = threading.Event(), threading.Event()
    written: list[object] = []

    def hang(*args: Any, **kwargs: Any) -> bool:
        written.append(args[0])
        under_way.set()
        assert go_on.wait(20)
        raise Refused(Code.UNWRITABLE, "not sent: fake")

    # The settler keeps the function it was given, which calls this.
    monkeypatch.setattr(service.journal, "settle", hang)
    harness.settle_every = 0.01
    async with anyio.create_task_group() as group:
        if tasks:
            service.run_action_tasks(group)
            await anyio.to_thread.run_sync(under_way.wait, 10)
        async with anyio.create_task_group() as closing:
            closing.start_soon(service.close_actions)
            try:
                # Not held here before the row is written: ask until another gets it.
                await until(Lease(server.setup.db, "another").acquire)
                assert not harness.lease.held
            finally:
                go_on.set()
        group.cancel_scope.cancel()
    if not tasks:
        # Once the lease is given up, no further write is begun.
        assert written == [attempt]


async def test_a_cancel_does_not_cut_the_close_short(tmp_path: Path, registered: None) -> None:
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    assert harness.lease.acquire()
    with anyio.CancelScope() as scope:
        scope.cancel()
        await server.service.close_actions()
    assert not harness.lease.held
    assert Lease(server.setup.db, "another").acquire()


def test_a_stop_has_the_time_to_give_the_lease_up() -> None:
    # A row waits for a thread that is writing one, then for the database.
    row = 2 * BRIEF_WRITE_SECONDS
    release = RELEASE_BUSY_SECONDS + row
    end = LAST_RETRY_SECONDS + release
    # After calls that were ended and requests that did not finish.
    assert ANSWERS_SECONDS + GRACE_SECONDS + LAST_RETRY_SECONDS + RELEASE_BUSY_SECONDS < (
        BUDGET_SECONDS
    )
    # After a lease turn that met a held database just before the stop, and logged it twice.
    assert RENEW_BUSY_SECONDS + 2 * row + end < BUDGET_SECONDS
    # After one that took the lease over and could not record it: the journal's own lock, the
    # directory's, and the database twice, with no other thread writing the log.
    assert RENEW_BUSY_SECONDS + 4 * TAKEOVER_WAIT_SECONDS + 2 * BRIEF_WRITE_SECONDS + end < (
        BUDGET_SECONDS
    )


@pytest.mark.timing
def test_the_record_of_a_takeover_waits_only_briefly(tmp_path: Path, registered: None) -> None:
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    record = harness.lease._took_over
    assert record is not None
    record(1)
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        began = time.monotonic()
        with pytest.raises(Refused):
            record(2)
        took = time.monotonic() - began
    finally:
        other.close()
    assert took < 4 * TAKEOVER_WAIT_SECONDS + 0.5
    record(2)
    rows = server.service.journal.rows()
    assert [r["epoch"] for r in rows if r["event"] == "lease"] == [1, 2]


def app_log(db: Database) -> list[str]:
    return [r.message for r in db.logs_after(0) if r.logger == "mcparr.writes.harness"]


def test_the_log_says_that_the_database_was_busy_once_it_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    monkeypatch.setattr(lease_module, "RENEW_BUSY_SECONDS", 0.05)
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    with logging_to(server.setup.db):
        try:
            other.execute("BEGIN IMMEDIATE")
            harness._lease_turn()
            harness._lease_turn()
        finally:
            other.close()
        assert app_log(server.setup.db) == []
        harness._lease_turn()
        harness._lease_turn()
    assert harness.lease.held
    assert app_log(server.setup.db) == [DATABASE_WAS_BUSY]


def test_a_busy_database_is_not_called_another_server(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    monkeypatch.setattr(lease_module, "RENEW_BUSY_SECONDS", 0.05)
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    assert Lease(server.setup.db, "another").acquire()
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        harness._lease_turn()
    finally:
        other.close()
    harness._lease_turn()
    harness._lease_turn()
    said = [r.getMessage() for r in caplog.records if r.name == "mcparr.writes.harness"]
    # The database answers and another holds the lease: nothing was busy since, so no line says
    # it after the one that says who holds it.
    assert said == [DATABASE_BUSY, HELD_ELSEWHERE]


def test_a_brief_row_does_not_wait_for_a_thread_that_is_writing_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "mcparr.db")
    with logging_to(db):
        handler = next(
            h for h in logging.getLogger("mcparr").handlers if isinstance(h, DatabaseLogHandler)
        )
        held, let_go = threading.Event(), threading.Event()

        def writer() -> None:
            handler.acquire()
            held.set()
            let_go.wait(20)
            handler.release()

        thread = threading.Thread(target=writer)
        thread.start()
        # How long the row is ready to wait for that thread. Read from what it asks of the
        # handler's lock and not from the clock, which a busy machine stretches.
        waits: list[float] = []
        lock = handler.lock
        assert lock is not None
        take, give = lock.acquire, lock.release

        class Asked:
            def acquire(self, blocking: bool = True, timeout: float = -1) -> bool:
                waits.append(timeout)
                return take(blocking, timeout)

            def release(self) -> None:
                give()

        try:
            assert held.wait(10)
            with monkeypatch.context() as patched:
                patched.setattr(handler, "lock", Asked())
                with brief_writes():
                    logging.getLogger("mcparr.test").warning("fake, skipped")
        finally:
            let_go.set()
            thread.join()
        with brief_writes():
            logging.getLogger("mcparr.test").warning("fake, kept")
    assert waits == [BRIEF_WRITE_SECONDS]
    assert [r.message for r in db.logs_after(0)] == ["fake, kept"]


def test_a_row_logged_during_a_write_is_left_out_where_the_lock_is_not_free(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "mcparr.db")
    rows: list[str] = []

    def add_log(**row: Any) -> None:
        rows.append(row["message"])
        if len(rows) == 1:
            logging.getLogger("mcparr.test").warning("fake, logged by the write")

    monkeypatch.setattr(db, "add_log", add_log)
    taken: list[bool] = []

    def take(self: DatabaseLogHandler) -> bool:
        taken.append(len(taken) < 2)
        if taken[-1]:
            self.acquire()
        return taken[-1]

    monkeypatch.setattr(DatabaseLogHandler, "_take", take)
    with logging_to(db):
        logging.getLogger("mcparr.test").warning("fake")
    assert taken == [True, True, False]
    assert rows == ["fake"]


@contextlib.contextmanager
def logging_to(db: Database) -> Iterator[None]:
    """The log as the server sets it up: each row is also written to ``db``."""
    logger = configure_logging(db, process="test", level="info", stdio=False)
    try:
        yield
    finally:
        for handler in list(logger.handlers):
            logger.removeHandler(handler)
        logger.propagate = True


def waits_asked(db: Database, monkeypatch: pytest.MonkeyPatch) -> list[float | None]:
    """How long each write from here on is ready to wait for ``db``. Read from what it asks of
    SQLite and not from the clock, which a busy machine stretches."""
    waits: list[float | None] = []
    connect = db._connect

    def asked(**given: Any) -> Any:
        if given.get("begin", "BEGIN IMMEDIATE") == "BEGIN IMMEDIATE":
            waits.append(given.get("busy"))
        return connect(**given)

    monkeypatch.setattr(db, "_connect", asked)
    return waits


async def test_a_held_database_holds_a_turn_and_its_log_row_only_briefly(
    tmp_path: Path, registered: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    with logging_to(server.setup.db):
        try:
            other.execute("BEGIN IMMEDIATE")
            waits = waits_asked(server.setup.db, monkeypatch)
            await anyio.to_thread.run_sync(harness._lease_turn)
            monkeypatch.undo()
        finally:
            other.close()
    # One wait for the lease, one brief one for each of the two log rows.
    assert waits == [RENEW_BUSY_SECONDS, BRIEF_WRITE_SECONDS, BRIEF_WRITE_SECONDS]
    assert not harness.lease.held


async def test_a_held_database_holds_the_close_only_briefly(
    tmp_path: Path,
    registered: None,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    assert harness.lease.acquire()
    row = lease_row(server.setup.db)
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    with logging_to(server.setup.db):
        logging.getLogger("mcparr").addHandler(caplog.handler)
        try:
            other.execute("BEGIN IMMEDIATE")
            waits = waits_asked(server.setup.db, monkeypatch)
            with anyio.fail_after(60):
                await server.service.close_actions()
            monkeypatch.undo()
        finally:
            other.close()
    # The release and its log row, each a brief wait.
    assert waits == [RELEASE_BUSY_SECONDS, BRIEF_WRITE_SECONDS]
    assert not harness.lease.held
    assert lease_row(server.setup.db) == row
    assert "the write lease was not released" in [r.getMessage() for r in caplog.records]


def test_log_rows_are_brief_only_inside_the_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = Database(tmp_path / "mcparr.db")
    waits: list[object] = []
    monkeypatch.setattr(db, "add_log", lambda **row: waits.append(row["busy"]))
    with logging_to(db):
        log = logging.getLogger("mcparr.test")
        with brief_writes():
            with brief_writes():
                log.warning("fake")
            log.warning("fake")
        log.warning("fake")
    assert waits == [BRIEF_WRITE_SECONDS, BRIEF_WRITE_SECONDS, None]


# --- one journal ----------------------------------------------------------------------------------


async def test_the_process_has_one_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    write_server_config(tmp_path, ON)
    made: list[Journal] = []
    looked: list[Journal] = []
    states: list[Any] = []
    real_init, real_state = Journal.__init__, cli.web_state

    def init(self: Journal, *args: Any, **kwargs: Any) -> None:
        made.append(self)
        real_init(self, *args, **kwargs)

    def web_state(*args: Any) -> Any:
        states.append(real_state(*args))
        return states[-1]

    def tend(journal: Journal, *args: Any, **kwargs: Any) -> None:
        looked.append(journal)

    monkeypatch.setattr(Journal, "__init__", init)
    monkeypatch.setattr(cli, "web_state", web_state)
    monkeypatch.setattr(cli, "tend_journal", tend)

    async def during(service: McpService) -> None:
        await until(lambda: looked and harness_of(service).lease.held)

    service = await served(monkeypatch, tmp_path, during)
    assert made == [service.journal]
    assert looked[0] is service.journal
    assert harness_of(service).settler._journal is service.journal
    [state] = states
    assert state.changes is service.change_log
    assert service.change_log is not None
    assert service.change_log._journal is service.journal


# --- the hourly look ------------------------------------------------------------------------------


def looking(tmp_path: Path, free: int) -> tuple[Journal, Health]:
    health = Health()
    db = Database(tmp_path / "mcparr.db")
    return Journal(db, health=health, disk_free=lambda path: free), health


@pytest.mark.parametrize("changes_on", [False, True])
def test_the_disk_is_looked_at_before_there_is_a_journal_where_changes_are_on(
    tmp_path: Path, changes_on: bool
) -> None:
    journal, health = looking(tmp_path, 1)
    cli.tend_journal(journal, changes_on=changes_on)
    assert [m.key for m in health.messages()] == (["writes:disk"] if changes_on else [])
    assert not (tmp_path / KEY_FILE).exists()
    assert not (tmp_path / HEAD_FILE).exists()
    assert journal.rows() == []


def test_a_message_of_something_else_does_not_start_a_look(tmp_path: Path) -> None:
    journal, health = looking(tmp_path, 1)
    health.set("http:files", Severity.ERROR, "fake, and about writes: nothing")
    cli.tend_journal(journal)
    assert [m.key for m in health.messages()] == ["http:files"]


def test_a_message_that_is_over_is_taken_down_with_no_journal(tmp_path: Path) -> None:
    journal, health = looking(tmp_path, 10 * 1024**3)
    health.set("writes:disk", Severity.ERROR, "fake")
    cli.tend_journal(journal)
    assert health.messages() == []


@pytest.mark.parametrize(
    ("writes", "changes_on"), [(ON, True), ({"enabled": False}, False), (None, False)]
)
async def test_the_hourly_look_is_told_whether_changes_are_on(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, writes: object, changes_on: bool
) -> None:
    write_server_config(tmp_path, writes)
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(cli, "tend_journal", lambda journal, *a, **k: seen.append(k))

    async def during(service: McpService) -> None:
        await until(lambda: seen)

    await served(monkeypatch, tmp_path, during)
    assert seen[0] == {"changes_on": changes_on}


# --- the server process ---------------------------------------------------------------------------


def write_server_config(data_dir: Path, writes: object) -> None:
    with socket.create_server(("127.0.0.1", 0)) as free:
        port = free.getsockname()[1]
    document: dict[str, Any] = {"server": {"port": port}}
    if writes is not None:
        document["writes"] = writes
    (data_dir / "config.yaml").write_text(yaml.safe_dump(document), encoding="utf-8")


async def served(
    monkeypatch: pytest.MonkeyPatch, data_dir: Path, during: Callable[[McpService], Any]
) -> McpService:
    """One run of the server process, stopped once ``during`` returned."""
    made: list[McpService] = []

    class Captured(McpService):
        def __init__(self, **kwargs: Any) -> None:
            super().__init__(**kwargs)
            made.append(self)

    monkeypatch.setattr(cli, "McpService", Captured)
    stop = anyio.Event()
    with anyio.fail_after(30):
        async with anyio.create_task_group() as group:

            async def serve() -> None:
                await cli.serve_http(data_dir, kinds=FAKE_SERVICE_KINDS, env={}, stop=stop)

            group.start_soon(serve)
            await until(lambda: made)
            await during(made[0])
            stop.set()
    return made[0]


async def a_while(service: McpService) -> None:
    await anyio.sleep(0.3)


@pytest.mark.parametrize(
    ("actions", "writes"),
    [("none", None), ("none", ON), ("shipped", None), ("fixture", None)],
    ids=["0", "on", "shipped-off", "off"],
)
async def test_a_server_with_no_action_or_no_switch_writes_nothing_new(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions: str, writes: object
) -> None:
    if actions != "shipped":
        register(monkeypatch, *([action()] if actions == "fixture" else []))
    write_server_config(tmp_path, writes)
    service = await served(monkeypatch, tmp_path, a_while)
    assert lease_row(service._db) is None
    assert message_of(service, HEALTH_LEASE) is None
    assert message_of(service, HEALTH_PENDING) is None
    if writes is None:
        assert not (tmp_path / KEY_FILE).exists()
        assert not (tmp_path / HEAD_FILE).exists()
        assert service.journal.rows() == []


async def test_with_no_action_the_server_starts_no_task_for_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch)
    write_server_config(tmp_path, ON)

    async def look(service: McpService) -> None:
        await anyio.sleep(0.3)
        assert harness_of(service)._scopes == []

    await served(monkeypatch, tmp_path, look)


@pytest.mark.parametrize("in_flight", [False, True])
async def test_the_server_process_takes_the_lease_and_gives_it_up_at_its_stop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None, in_flight: bool
) -> None:
    write_server_config(tmp_path, ON)
    held_open: list[contextlib.AbstractContextManager[None]] = []

    async def during(service: McpService) -> None:
        harness = harness_of(service)
        await until(lambda: harness.lease.held)
        if in_flight:
            # A change that is still on its way when the server has stopped serving.
            held_open.append(harness.applying())
            held_open[0].__enter__()

    service = await served(monkeypatch, tmp_path, during)
    row = lease_row(service._db)
    assert row is not None
    assert row[0] == service.journal.process
    assert Lease(service._db, "another").acquire() is not in_flight


@pytest.mark.parametrize("on", [True, False])
def test_the_limits_message_goes_once_changes_are_switched_off(
    tmp_path: Path, registered: None, on: bool
) -> None:
    server = server_of(tmp_path / "s", SWITCHES if on else {**SWITCHES, "enabled": False})
    server.service._health.set("writes:limits", Severity.ERROR, "fake")
    harness_of(server.service)._lease_turn()
    assert (message_of(server.service, "writes:limits") is not None) is on


def test_a_lease_whose_holder_cannot_be_told_is_a_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    monkeypatch.setattr(lease_module, "RENEW_BUSY_SECONDS", 0.05)
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        harness._lease_turn()
    finally:
        other.close()
    assert message_of(server.service, HEALTH_LEASE) == LEASE_MESSAGE
    assert severity_of(server.service, HEALTH_LEASE) is Severity.WARNING


def test_a_renewal_that_fails_while_the_lease_is_held_says_nothing(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Busy and not blocked: no message, and no line later about a time without actions."""
    monkeypatch.setattr(lease_module, "RENEW_BUSY_SECONDS", 0.05)
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    harness._lease_turn()
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        harness._lease_turn()
    finally:
        other.close()
    assert harness.lease.held
    assert harness.lease.renewal_failed
    harness._lease_turn()
    assert message_of(server.service, HEALTH_LEASE) is None
    assert not [r for r in caplog.records if r.name == "mcparr.writes.harness"]


def test_the_pause_after_a_restored_backup_is_on_status_with_its_end(
    tmp_path: Path, registered: None
) -> None:
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    harness._lease_turn()
    assert message_of(service, HEALTH_RESTORED) is None
    # A head file that is gone locks the journal, as a restored database does.
    (server.setup.db.path.parent / "journal.head").unlink()
    service.journal.acknowledge_restore("owner")
    before = time.time()
    harness._lease_turn()
    [message] = [m for m in service._health.messages() if m.key == HEALTH_RESTORED]
    assert message.message == RESTORED_MESSAGE
    assert message.until is not None
    assert before + 3500 < message.until < time.time() + 3601
    server.setup.write(config({**SWITCHES, "enabled": False}))
    service.use(server.setup.load())
    harness._lease_turn()
    assert message_of(service, HEALTH_RESTORED) is None


async def test_a_late_end_is_counted_by_the_limits(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    harness = harness_of(server_of(tmp_path / "s").service)
    looked: list[str] = []
    monkeypatch.setattr(harness.limits, "observe", lambda: looked.append("limits"))
    await harness._tell_late_ends()
    assert looked == []
    harness._late_end("applied")
    await harness._tell_late_ends()
    assert looked == ["limits"]


async def test_a_look_that_fails_after_a_late_end_is_one_line_without_its_text(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = harness_of(server_of(tmp_path / "s").service)

    def broken() -> None:
        raise RuntimeError("fake-marker-in-an-exception")

    monkeypatch.setattr(harness.limits, "observe", broken)
    harness._late_end("applied")
    await harness._tell_late_ends()
    [record] = [r for r in caplog.records if "after a late end" in r.getMessage()]
    assert "(RuntimeError at " in record.getMessage()
    assert record.exc_info is None
    assert "fake-marker" not in caplog.text


# --- a journal that another process has locked ----------------------------------------------------

# Takes the lock an append takes on the data directory, says so and keeps it until its input ends:
# what a frozen server holds.
_HOLD = """
import fcntl, os, sys
fcntl.flock(os.open(sys.argv[1], os.O_RDONLY), fcntl.LOCK_EX)
print("held", flush=True)
sys.stdin.read()
"""


@contextlib.contextmanager
def held_by_another_process(data_dir: Path) -> Iterator[None]:
    with subprocess.Popen(
        [sys.executable, "-I", "-c", _HOLD, str(data_dir)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
    ) as other:
        assert other.stdout is not None
        assert other.stdout.readline() == b"held\n"
        yield


async def test_status_says_so_while_the_holder_of_the_lease_cannot_reach_the_journal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    monkeypatch.setattr(journal_module, "LOCK_SECONDS", 0.02)
    monkeypatch.setattr(cli, "JOURNAL_LOOK_SECONDS", 0.01)
    server = server_of(tmp_path / "s")
    service = server.service
    harness = harness_of(service)
    log = service.change_log
    assert log is not None
    now = [1000.0]
    monkeypatch.setattr(log, "_clock", lambda: now[0])
    told: list[float] = []
    tell = harness.tell_journal

    def counted(shut_for: float) -> None:
        tell(shut_for)
        told.append(shut_for)

    monkeypatch.setattr(harness, "tell_journal", counted)

    async def two_looks() -> None:
        seen = len(told)
        await until(lambda: len(told) >= seen + 2)

    async with anyio.create_task_group() as group:
        group.start_soon(cli._watch_journal_forever, service)
        await two_looks()
        with held_by_another_process(server.setup.db.path.parent):
            await until(lambda: not log.open)
            # Without the lease, the message of the lease says why this server offers nothing.
            now[0] += BUSY_AFTER_SECONDS
            await two_looks()
            assert told[-1] >= BUSY_AFTER_SECONDS
            assert message_of(service, HEALTH_BUSY) is None
            # It takes the lease over: the journal has been silent long enough already.
            harness._lease_turn()
            assert harness.lease.held
            await two_looks()
            assert message_of(service, HEALTH_BUSY) == BUSY_MESSAGE
            assert severity_of(service, HEALTH_BUSY) is Severity.WARNING
        await until(lambda: message_of(service, HEALTH_BUSY) is None)
        assert log.open
        # Busy for less than that is not said.
        with held_by_another_process(server.setup.db.path.parent):
            await until(lambda: not log.open)
            now[0] += BUSY_AFTER_SECONDS - 1
            await two_looks()
            assert message_of(service, HEALTH_BUSY) is None
            now[0] += 1
            await two_looks()
            assert message_of(service, HEALTH_BUSY) == BUSY_MESSAGE
            # Switched off, there is no change to miss and nothing is looked at.
            server.setup.write(config({**SWITCHES, "enabled": False}))
            service.use(server.setup.load())
            await until(lambda: message_of(service, HEALTH_BUSY) is None)
        group.cancel_scope.cancel()


@pytest.mark.parametrize("other", [None, "writes:journal", "writes:locked", "writes:clock"])
def test_a_journal_that_says_why_itself_gets_no_second_message(
    tmp_path: Path, registered: None, other: str | None
) -> None:
    harness = harness_of(server_of(tmp_path / "s").service)
    harness._lease_turn()
    if other is not None:
        harness._health.set(other, Severity.ERROR, "fake")
    harness.tell_journal(BUSY_AFTER_SECONDS)
    assert (message_of(harness._service, HEALTH_BUSY) is not None) is (other is None)


def pause_of(tmp_path: Path, writes: dict[str, Any]) -> Server:
    """A server just after a restored backup was acknowledged."""
    server = server_of(tmp_path / "s", writes)
    harness_of(server.service)._lease_turn()
    (server.setup.db.path.parent / HEAD_FILE).unlink()
    server.service.journal.acknowledge_restore("owner")
    return server


@pytest.mark.parametrize("on", [True, False])
def test_no_pause_is_said_where_nothing_is_switched_on(
    tmp_path: Path, registered: None, on: bool
) -> None:
    server = pause_of(tmp_path, SWITCHES if on else {"enabled": True})
    harness = harness_of(server.service)
    harness._lease_turn()
    assert (message_of(server.service, HEALTH_RESTORED) is not None) is on
    assert (running_state(server.service).paused_until is not None) is on


@pytest.mark.parametrize("who", [Confirmer.PERSON, Confirmer.MODEL])
def test_the_pause_covers_the_questions_where_a_person_confirms(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None, who: Confirmer
) -> None:
    server = pause_of(tmp_path, SWITCHES)
    harness = harness_of(server.service)
    only_questions = LimitSettings(
        caps=dict.fromkeys(ActionClass, Caps(None, None)),
        cooldown_minutes=None,
        pause_minutes=None,
    )
    monkeypatch.setattr(harness.limits, "_settings", lambda: only_questions)
    monkeypatch.setattr(harness.previews, "confirmer_of", lambda *a, **k: who)
    assert (harness.restore_left() is not None) is (who is Confirmer.PERSON)


def test_the_pause_covers_the_questions_of_an_action_whose_plan_may_ask_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    server = pause_of(tmp_path, SWITCHES)
    harness = harness_of(server.service)
    only_questions = LimitSettings(
        caps=dict.fromkeys(ActionClass, Caps(None, None)),
        cooldown_minutes=None,
        pause_minutes=None,
    )
    monkeypatch.setattr(harness.limits, "_settings", lambda: only_questions)
    monkeypatch.setattr(harness.previews, "confirmer_of", lambda *a, **k: Confirmer.MODEL)
    assert harness.restore_left() is None
    actions = dict(server.service.actions.actions)
    name, spec = next(iter(actions.items()))
    actions[name] = replace(spec, plan_reasons=frozenset({PersonReason.NEW_NAME}))
    registry = replace(server.service.actions, actions=actions)
    monkeypatch.setattr(server.service, "actions", registry)
    assert harness.restore_left() is not None


def test_a_pause_that_cannot_be_looked_at_costs_one_line_and_not_the_lease(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    registered: None,
    caplog: pytest.LogCaptureFixture,
) -> None:
    harness = harness_of(server_of(tmp_path / "s").service)

    def broken() -> None:
        raise RuntimeError("fake-marker-in-an-exception")

    monkeypatch.setattr(harness, "restore_left", broken)
    harness._lease_turn()
    harness._lease_turn()
    assert harness.lease.held
    [record] = [r for r in caplog.records if "restored backup" in r.getMessage()]
    assert "(RuntimeError at " in record.getMessage()
    assert record.exc_info is None
    assert "fake-marker" not in caplog.text


def test_a_busy_database_leaves_the_pause_to_the_next_turn(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, registered: None
) -> None:
    monkeypatch.setattr(lease_module, "RENEW_BUSY_SECONDS", 0.05)
    server = server_of(tmp_path / "s")
    harness = harness_of(server.service)
    harness._lease_turn()
    asked: list[bool] = []
    monkeypatch.setattr(harness, "restore_left", lambda: asked.append(True))
    other = sqlite3.connect(server.setup.db.path, isolation_level=None)
    try:
        other.execute("BEGIN IMMEDIATE")
        harness._lease_turn()
    finally:
        other.close()
    assert harness.lease.renewal_failed
    assert asked == []
    harness._lease_turn()
    assert asked == [True]
