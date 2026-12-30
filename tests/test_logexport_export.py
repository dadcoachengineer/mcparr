"""Log export transports and the exporter (PRD section 8), against fake collectors on 127.0.0.1."""

from __future__ import annotations

import contextlib
import io
import json
import select
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Any

import anyio
import pytest
import trustme
from syslog_collector import tcp_collector, udp_collector, until

from mcparr.applog import configure_logging
from mcparr.config import LogDestination
from mcparr.db import ActivityEntry, Database
from mcparr.health import Health, Severity
from mcparr.logexport.exporter import (
    LEASE_HEALTH_KEY,
    LEASE_SECONDS,
    Exporter,
    health_keys,
    send_probe,
)

pytestmark = pytest.mark.anyio


def dest(port: int, **fields: Any) -> LogDestination:
    return LogDestination.model_validate(
        {"name": "collector", "host": "127.0.0.1", "port": port, "transport": "tcp", **fields}
    )


def messages(records: list[bytes]) -> list[str]:
    return [json.loads(r[r.index(b"{") :])["message"] for r in records]


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mcparr.db")


def add(db: Database, *texts: str, process: str = "server", when: float = 1e9) -> None:
    for text in texts:
        db.add_log(time=when, level="info", logger="mcparr.test", process=process, message=text)


class Running:
    def __init__(self, exporter: Exporter, scope: anyio.CancelScope) -> None:
        self.exporter = exporter
        self.scope = scope


async def start(
    group: anyio.abc.TaskGroup, db: Database, destinations: list[LogDestination], health: Health
) -> Running:
    exporter = Exporter(
        db,
        lambda: destinations,
        health,
        hostname="test-host",
        poll_seconds=0.02,
        renew_seconds=0.05,
        first_backoff_seconds=0.05,
    )
    scope = anyio.CancelScope()

    async def run() -> None:
        with scope:
            await exporter.run()

    group.start_soon(run)
    return Running(exporter, scope)


# --- transports ---------------------------------------------------------------------------------


@pytest.fixture(scope="module")
def ca() -> trustme.CA:
    return trustme.CA()


def server_context(ca: trustme.CA, name: str = "127.0.0.1") -> ssl.SSLContext:
    context = ssl.create_default_context(ssl.Purpose.CLIENT_AUTH)
    ca.issue_cert(name).configure_cert(context)
    return context


async def test_udp_sends_one_datagram_per_record() -> None:
    async with udp_collector() as collected:
        destination = dest(collected.port, transport="udp")
        await send_probe(destination, hostname="h", now=1e9)
        await until(lambda: len(collected.datagrams) == 1)
    assert not collected.datagrams[0].endswith(b"\n")
    assert messages(collected.datagrams) == ["MCParr log export test message"]


@pytest.mark.parametrize("framing", ["newline", "octet-counting"])
async def test_tcp_framings(framing: str) -> None:
    async with tcp_collector() as collected:
        destination = dest(collected.port, framing=framing)
        await send_probe(destination, hostname="h", now=1e9)
        await send_probe(destination, hostname="h", now=1e9)
        records = collected.lines if framing == "newline" else collected.counted
        await until(lambda: len(records()) == 2)
    assert messages(records()) == ["MCParr log export test message"] * 2


async def test_tls_uses_octet_counting_and_checks_the_certificate(
    ca: trustme.CA, tmp_path: Path
) -> None:
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(str(ca_file))
    async with tcp_collector(tls=server_context(ca)) as collected:
        trusted = dest(collected.port, transport="tls", tls_ca_file=str(ca_file))
        await send_probe(trusted, hostname="h", now=1e9)
        await until(lambda: len(collected.counted()) == 1)
        assert messages(collected.counted()) == ["MCParr log export test message"]

        # The system's CAs do not know this one: refused, nothing sent.
        with pytest.raises(ssl.SSLError):
            await send_probe(dest(collected.port, transport="tls"), hostname="h", now=1e9)
        # Checks switched off: sent.
        await send_probe(
            dest(collected.port, transport="tls", tls_verify=False), hostname="h", now=1e9
        )
        await until(lambda: len(collected.counted()) == 2)


async def test_tls_refuses_a_certificate_for_another_name(ca: trustme.CA, tmp_path: Path) -> None:
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(str(ca_file))
    async with tcp_collector(tls=server_context(ca, "collector.example.com")) as collected:
        destination = dest(collected.port, transport="tls", tls_ca_file=str(ca_file))
        with pytest.raises(ssl.SSLCertVerificationError):
            await send_probe(destination, hostname="h", now=1e9)
    assert collected.counted() == []


async def test_a_refused_connection_raises() -> None:
    with pytest.raises(OSError, match=r"(?i)connect|refused"):
        await send_probe(dest(free_port()), hostname="h", now=1e9)


# --- the exporter -------------------------------------------------------------------------------


async def test_new_records_are_sent_in_order_and_old_ones_are_not(db: Database) -> None:
    add(db, "before the destination existed")
    health = Health()
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        running = await start(group, db, [dest(collected.port)], health)
        await until(lambda: db.export_cursors("collector") != {})
        add(db, "one", "two")
        db.add_activity(ActivityEntry(1e9, "client-a", "stack_health", None, "{}", "ok", 3, 10))
        add(db, "three", process="stdio-42")
        await until(lambda: len(collected.lines()) == 4)
        running.scope.cancel()
    sent = [json.loads(r[r.index(b"{") :]) for r in collected.lines()]
    assert [(e["stream"], e["message"]) for e in sent if e["stream"] == "app"] == [
        ("app", "one"),
        ("app", "two"),
        ("app", "three"),
    ]
    assert [e["tool"] for e in sent if e["stream"] == "activity"] == ["stack_health"]
    assert [e["process"] for e in sent if e["stream"] == "app"] == ["server", "server", "stdio-42"]
    assert health.messages() == []


async def test_a_restart_neither_loses_nor_repeats(db: Database) -> None:
    async with tcp_collector() as collected:
        async with anyio.create_task_group() as group:
            running = await start(group, db, [dest(collected.port)], Health())
            await until(lambda: db.export_cursors("collector") != {})
            add(db, "one", "two")
            await until(lambda: len(collected.lines()) == 2)
            # The place is saved after the send. A restart before it is saved sends the batch
            # again (documented for a process stopped between the two), so wait for it: the
            # promise is for a restart that comes after the export has settled.
            await until(lambda: db.export_cursors("collector").get("app") == 2)
            running.scope.cancel()
        # Written while no server runs, by a stdio process.
        add(Database(db.path), "three", process="stdio-7")
        async with anyio.create_task_group() as group:
            running = await start(group, db, [dest(collected.port)], Health())
            await until(lambda: len(collected.lines()) == 3)
            add(db, "four")
            await until(lambda: len(collected.lines()) == 4)
            running.scope.cancel()
    assert messages(collected.lines()) == ["one", "two", "three", "four"]


async def test_a_down_destination_catches_up_when_it_returns(db: Database) -> None:
    port = free_port()
    health = Health()
    async with anyio.create_task_group() as group:
        running = await start(group, db, [dest(port)], health)
        await until(lambda: db.export_cursors("collector") != {})
        add(db, *(f"record {n}" for n in range(250)))
        failing = health_keys("collector")[0]
        await until(lambda: any(m.key == failing for m in health.messages()))
        [message] = [m for m in health.messages() if m.key == failing]
        assert message.severity is Severity.ERROR
        assert "fails" in message.message
        async with tcp_collector(port) as collected:
            await until(lambda: len(collected.lines()) == 250)
            await until(lambda: all(m.key != failing for m in health.messages()))
        running.scope.cancel()
    assert messages(collected.lines()) == [f"record {n}" for n in range(250)]


async def test_a_peer_that_closes_is_noticed_before_records_are_lost(db: Database) -> None:
    port = free_port()
    async with anyio.create_task_group() as group:
        running = await start(group, db, [dest(port)], Health())
        async with tcp_collector(port) as first:
            await until(lambda: db.export_cursors("collector") != {} and first.connections == 1)
            add(db, "one")
            await until(lambda: len(first.lines()) == 1)
        # The collector restarted; the old connection is gone.
        async with tcp_collector(port) as second:
            await anyio.sleep(0.2)
            add(db, "two")
            await until(lambda: len(second.lines()) == 1)
        running.scope.cancel()
    assert messages(second.lines()) == ["two"]


async def test_records_removed_by_retention_before_they_were_sent_are_a_counted_gap(
    db: Database,
) -> None:
    port = free_port()
    health = Health()
    async with anyio.create_task_group() as group:
        running = await start(group, db, [dest(port)], health)
        await until(lambda: db.export_cursors("collector") != {})
        add(db, "old one", "old two", "old three", when=1000.0)
        add(db, "new", when=9e9)
        db.prune(activity_days=1, log_days=1, now=9e9)
        async with tcp_collector(port) as collected:
            await until(lambda: len(collected.lines()) >= 1)
        running.scope.cancel()
    assert messages(collected.lines())[0] == "new"
    gap = health_keys("collector")[2]
    [message] = [m for m in health.messages() if m.key == gap]
    assert "missed 3 records" in message.message


async def test_only_one_server_exports(db: Database) -> None:
    first_health, second_health = Health(), Health()
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        first = await start(group, db, [dest(collected.port)], first_health)
        await until(lambda: db.export_cursors("collector") != {})
        second = await start(group, Database(db.path), [dest(collected.port)], second_health)
        await until(lambda: any(m.key == LEASE_HEALTH_KEY for m in second_health.messages()))
        add(db, "one", "two", "three")
        await until(lambda: len(collected.lines()) == 3)
        await anyio.sleep(0.3)
        assert len(collected.lines()) == 3
        # The first stops and releases the lease; the second takes over without repeating.
        first.scope.cancel()
        await until(lambda: not second_health.messages())
        add(db, "four")
        await until(lambda: len(collected.lines()) == 4)
        second.scope.cancel()
    assert messages(collected.lines()) == ["one", "two", "three", "four"]


async def test_places_are_forgotten_again_after_the_lease_comes_back(db: Database) -> None:
    # #35: with its streams unchanged, a server that lost the lease and took it back skipped the
    # delete, so a place another server left (for a destination since switched off) stayed.
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        running = await start(group, db, [dest(collected.port)], Health())
        await until(lambda: db.export_cursors("collector") != {})
        await anyio.sleep(0.1)
        # Taken as by a server whose clock is past this one's lease: this one loses it.
        later = time.time() + LEASE_SECONDS + 1
        assert db.take_export_lease("other-server", now=later, seconds=1)
        await anyio.sleep(0.2)
        db.save_export_cursor("left-by-other", "app", 5)
        db.release_export_lease("other-server")
        await until(lambda: db.export_cursors("left-by-other") == {})
        running.scope.cancel()
    assert db.export_cursors("collector") != {}


async def test_a_destination_switched_off_or_changed_is_followed(db: Database) -> None:
    destinations: list[LogDestination] = []
    health = Health()
    async with tcp_collector() as a, tcp_collector() as b, anyio.create_task_group() as group:
        exporter = Exporter(
            db, lambda: destinations, health, hostname="h", poll_seconds=0.02, renew_seconds=0.05
        )
        group.start_soon(exporter.run)
        destinations.append(dest(a.port))
        await until(lambda: db.export_cursors("collector") != {})
        add(db, "to a")
        await until(lambda: len(a.lines()) == 1)
        destinations[0] = dest(b.port)
        await until(lambda: b.connections == 1)  # so the task that sent to a has ended
        add(db, "to b")
        await until(lambda: len(b.lines()) == 1)
        destinations[0] = dest(b.port, enabled=False)
        # Its place goes once its task has ended.
        await until(lambda: db.export_cursors("collector") == {})
        add(db, "to nobody")
        await anyio.sleep(0.3)
        group.cancel_scope.cancel()
    assert messages(a.lines()) == ["to a"]
    assert messages(b.lines()) == ["to b"]


async def test_only_the_chosen_streams_are_sent(db: Database) -> None:
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        running = await start(group, db, [dest(collected.port, app_log=False)], Health())
        await until(lambda: db.export_cursors("collector") != {})
        add(db, "not sent")
        db.add_activity(ActivityEntry(1e9, "client-a", "stack_health", None, "{}", "ok", 3, 10))
        await until(lambda: len(collected.lines()) == 1)
        await anyio.sleep(0.2)
        running.scope.cancel()
    [sent] = [json.loads(r[r.index(b"{") :]) for r in collected.lines()]
    assert sent["stream"] == "activity"


async def test_a_seeded_secret_never_reaches_the_collector(db: Database) -> None:
    logger = configure_logging(
        db, process="server", level="info", stdio=False, stream=io.StringIO()
    )
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        running = await start(group, db, [dest(collected.port)], Health())
        await until(lambda: db.export_cursors("collector") != {})
        logger.getChild("test").info("calling /api?apikey=%s", "fake-api-key-0000")
        db.add_activity(
            ActivityEntry(1e9, "c", "t", None, '{"q": "apikey=[REDACTED]"}', "ok", 1, 1)
        )
        await until(lambda: b"calling" in collected.data and b"activity" in collected.data)
        running.scope.cancel()
    assert b"fake-api-key-0000" not in collected.data


async def test_the_exporter_sends_over_udp(db: Database) -> None:
    async with udp_collector() as collected, anyio.create_task_group() as group:
        running = await start(group, db, [dest(collected.port, transport="udp")], Health())
        await until(lambda: db.export_cursors("collector") != {})
        add(db, "one", "two")
        await until(lambda: len(collected.datagrams) == 2)
        running.scope.cancel()
    assert messages(collected.datagrams) == ["one", "two"]


async def test_a_destination_with_no_stream_sends_nothing(db: Database) -> None:
    health = Health()
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        destination = dest(collected.port, app_log=False, activity=False)
        running = await start(group, db, [destination], health)
        add(db, "not sent")
        await anyio.sleep(0.3)
        running.scope.cancel()
    assert (collected.connections, collected.data) == (0, bytearray())
    assert health.messages() == []


async def test_an_idle_tls_destination_keeps_one_connection(ca: trustme.CA, tmp_path: Path) -> None:
    ca_file = tmp_path / "ca.pem"
    ca.cert_pem.write_to_path(str(ca_file))
    db = Database(tmp_path / "mcparr.db")
    health = Health()
    async with (
        tcp_collector(tls=server_context(ca)) as collected,
        anyio.create_task_group() as group,
    ):
        destination = dest(collected.port, transport="tls", tls_ca_file=str(ca_file))
        running = await start(group, db, [destination], health)
        await until(lambda: collected.connections == 1)
        # TLS 1.3 session tickets arrive after the handshake; many idle polls pass.
        await anyio.sleep(0.5)
        add(db, "one", "two")
        await until(lambda: len(collected.counted()) == 2)
        await anyio.sleep(0.3)
        running.scope.cancel()
    assert collected.connections == 1
    assert messages(collected.counted()) == ["one", "two"]
    assert health.messages() == []


async def test_a_stream_switched_off_and_on_does_not_replay_what_it_skipped(db: Database) -> None:
    destinations = []
    health = Health()
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        destinations.append(dest(collected.port))
        running = await start(group, db, destinations, health)
        await until(lambda: db.export_cursors("collector") != {})
        add(db, "sent before")
        await until(lambda: len(collected.lines()) == 1)
        destinations[0] = dest(collected.port, app_log=False)
        await until(lambda: "app" not in db.export_cursors("collector"))
        add(db, "skipped while off", when=1000.0)
        db.prune(activity_days=1, log_days=1, now=9e9)  # removes it too: no gap to report
        destinations[0] = dest(collected.port)
        await until(lambda: "app" in db.export_cursors("collector"))
        add(db, "sent after")
        await until(lambda: len(collected.lines()) == 2)
        running.scope.cancel()
    assert messages(collected.lines()) == ["sent before", "sent after"]
    assert health.messages() == []


async def test_a_destination_removed_and_added_again_starts_afresh(db: Database) -> None:
    destinations = []
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        destinations.append(dest(collected.port))
        running = await start(group, db, destinations, Health())
        await until(lambda: db.export_cursors("collector") != {})
        add(db, "first")
        await until(lambda: len(collected.lines()) == 1)
        destinations.clear()
        await until(lambda: db.export_cursors("collector") == {})
        add(db, "while removed")
        destinations.append(dest(collected.port))
        await until(lambda: db.export_cursors("collector") != {})
        add(db, "after")
        await until(lambda: len(collected.lines()) == 2)
        running.scope.cancel()
    assert messages(collected.lines()) == ["first", "after"]


async def test_a_place_past_the_newest_record_starts_after_the_newest(db: Database) -> None:
    add(db, "old")
    db.save_export_cursor("collector", "app", 10_000)  # a database restored from a backup
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        running = await start(group, db, [dest(collected.port, activity=False)], Health())
        await until(lambda: db.export_cursors("collector") == {"app": 1})
        add(db, "new")
        await until(lambda: len(collected.lines()) == 1)
        running.scope.cancel()
    assert messages(collected.lines()) == ["new"]


async def test_a_collector_that_closes_after_every_batch_backs_off(db: Database) -> None:
    connections = 0

    async def one_batch(client: anyio.abc.SocketStream) -> None:
        nonlocal connections
        connections += 1
        async with client:
            with contextlib.suppress(anyio.EndOfStream, anyio.BrokenResourceError):
                await client.receive()

    health = Health()
    listener = await anyio.create_tcp_listener(local_host="127.0.0.1")
    port = listener.extra(anyio.abc.SocketAttribute.local_port)  # noqa: S610
    async with listener, anyio.create_task_group() as group:
        group.start_soon(listener.serve, one_batch)
        async with anyio.create_task_group() as exporting:
            running = await start(exporting, db, [dest(port)], health)
            await until(lambda: db.export_cursors("collector") != {})
            for n in range(30):
                add(db, f"record {n}")
                await anyio.sleep(0.05)
            running.scope.cancel()
        # The exporter has stopped, so no connection is on its way. Stop the listener only when it
        # holds none that it has not yet taken: asyncio's accept does not check that its future is
        # still open, so cancelling it in the turn that a connection reaches it raises
        # InvalidStateError out of the loop, and this collector connects again every backoff.
        raw = listener.listeners[0].extra(anyio.abc.SocketAttribute.raw_socket)  # noqa: S610
        await until(lambda: not select.select([raw], [], [], 0)[0])
        group.cancel_scope.cancel()
    # Backoff doubles from 0.05 s instead of starting over after each batch.
    assert connections <= 8
    assert any(m.key == health_keys("collector")[0] for m in health.messages())


@pytest.mark.parametrize("others", [0, 1])
async def test_a_removed_destination_saves_no_place_after_it_is_forgotten(
    db: Database, others: int
) -> None:
    # A batch's place is saved in a worker thread, which cancelling its task does not stop: the
    # place must not be saved after the exporter forgets it, or the destination, added again,
    # replays from there.
    real_save = db.save_export_cursor
    holding = threading.Event()
    entered = threading.Event()
    release = threading.Event()

    def save(destination: str, stream: str, last_id: int) -> None:
        if destination == "collector" and holding.is_set():
            entered.set()
            release.wait(10)
        real_save(destination, stream, last_id)

    db.save_export_cursor = save  # type: ignore[method-assign]
    destinations = []
    async with tcp_collector() as collected, anyio.create_task_group() as group:
        destinations.append(dest(collected.port))
        destinations.extend(dest(collected.port, name=f"other-{i}") for i in range(others))
        running = await start(group, db, destinations, Health())
        await until(lambda: db.export_cursors("collector") != {})
        holding.set()
        add(db, "first")
        await until(entered.is_set)
        del destinations[0]
        await anyio.sleep(0.2)  # many polls: the exporter sees the destination gone
        release.set()
        await until(lambda: db.export_cursors("collector") == {})
        await anyio.sleep(0.2)
        assert db.export_cursors("collector") == {}
        running.scope.cancel()


class _StopsAfter:
    """A connection that takes ``sent`` records and then waits, as one to a collector that has
    stopped reading does, until the call is cancelled."""

    framing = None

    def __init__(self, sent: int) -> None:
        self._sent = sent
        self.received: list[bytes] = []
        self.waiting = anyio.Event()

    async def send(self, data: bytes) -> None:
        if len(self.received) >= self._sent:
            self.waiting.set()
            await anyio.sleep_forever()
        self.received.append(data)


async def test_a_batch_cut_short_by_a_stop_saves_the_place_of_the_last_record_sent(
    db: Database,
) -> None:
    # #449: a stop that cancels the export in the middle of a batch must not leave the place at
    # the start of it, or the next start sends the same records again.
    destination = dest(1)
    add(db, "one", "two", "three")
    exporter = Exporter(db, lambda: [destination], Health(), hostname="test-host")
    connection = _StopsAfter(2)
    cursors = {"app": 0}
    async with anyio.create_task_group() as group:

        async def batch() -> None:
            await exporter._batch(destination, connection, ["app"], cursors)  # type: ignore[arg-type]

        group.start_soon(batch)
        await connection.waiting.wait()
        group.cancel_scope.cancel()
    assert len(connection.received) == 2
    assert cursors == {"app": 2}
    assert db.export_cursors("collector") == {"app": 2}
