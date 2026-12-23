"""The Settings, Logging API (PRD sections 7 and 8): log export destinations and their Test."""

from __future__ import annotations

import logging as std_logging
import socket
import ssl
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import yaml
from syslog_collector import tcp_collector, until
from test_web_instances import PASSWORD, Site

from mcparr.applog import DatabaseLogHandler
from mcparr.config import CONFIG_FILE
from mcparr.health import Severity
from mcparr.web import auth
from mcparr.web.api import InstanceTestSlots
from mcparr.web.logging_settings import probe_failure

pytestmark = pytest.mark.anyio

COLLECTOR = {"name": "collector", "host": "192.0.2.20", "transport": "tcp"}


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


async def logging(c: httpx.AsyncClient) -> dict[str, Any]:
    body: dict[str, Any] = (await c.get("/api/v1/settings/logging")).json()
    return body


async def save(
    c: httpx.AsyncClient, destinations: list[dict[str, Any]], **extra: Any
) -> httpx.Response:
    current = await logging(c)
    return await c.put(
        "/api/v1/settings/logging",
        json={"revision": current["revision"], "destinations": destinations, **extra},
    )


def saved(site: Site) -> list[dict[str, Any]]:
    data = yaml.safe_load((site.data_dir / CONFIG_FILE).read_text(encoding="utf-8")) or {}
    destinations: list[dict[str, Any]] = data.get("log_export", [])
    return destinations


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_no_destinations_at_first(site: Site) -> None:
    async with site.client() as c:
        body = await logging(c)
    assert body["destinations"] == []
    assert body["health"] == []
    assert isinstance(body["revision"], str)


async def test_adding_a_destination_needs_no_password_and_takes_none(site: Site) -> None:
    async with site.client() as c:
        sent = await save(c, [COLLECTOR], password=PASSWORD)
        assert sent.status_code == 400
        assert not (site.data_dir / CONFIG_FILE).exists()
        ok = await save(c, [COLLECTOR])
    assert ok.status_code == 200
    [shown] = ok.json()["destinations"]
    assert shown["port"] is None
    assert shown["format"] == "rfc5424"
    # Only what differs from the defaults is written.
    assert saved(site) == [COLLECTOR]


async def test_changing_where_logs_go_applies_when_it_is_saved(site: Site) -> None:
    async with site.client() as c:
        assert (await save(c, [COLLECTOR])).status_code == 200
        moved = await save(c, [{**COLLECTOR, "host": "198.51.100.7"}])
        assert moved.status_code == 200
        more = await save(
            c, [{**COLLECTOR, "host": "198.51.100.7", "activity": True, "port": 1514}]
        )
        assert more.status_code == 200
        off = await save(c, [{**COLLECTOR, "enabled": False}])
        assert off.status_code == 200
        on = await save(c, [COLLECTOR])
        assert on.status_code == 200
        assert saved(site) == [COLLECTOR]
        removed = await save(c, [])
        assert removed.status_code == 200
    assert saved(site) == []


async def test_an_unchanged_save_changes_nothing(site: Site) -> None:
    async with site.client() as c:
        await save(c, [COLLECTOR])
        current = (await logging(c))["destinations"]
        response = await save(c, current)
    assert response.status_code == 200
    assert saved(site) == [COLLECTOR]


@pytest.mark.parametrize(
    ("bad", "message"),
    [
        ({**COLLECTOR, "host": "http://192.0.2.20"}, "not a host name"),
        ({**COLLECTOR, "max_bytes": 10}, "max_bytes"),
        ({**COLLECTOR, "facility": "local9"}, "facility"),
        ({**COLLECTOR, "surprise": 1}, "surprise"),
        ({**COLLECTOR, "tls_ca_file": "ca\u0000.pem"}, "control characters"),
        ({**COLLECTOR, "tls_ca_file": ""}, "tls_ca_file"),
    ],
)
async def test_a_bad_destination_is_refused(site: Site, bad: dict[str, Any], message: str) -> None:
    async with site.client() as c:
        response = await save(c, [bad])
    assert response.status_code == 400
    assert message in response.json()["error"]
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_a_name_used_twice_and_a_stale_page_are_refused(site: Site) -> None:
    async with site.client() as c:
        twice = await save(c, [COLLECTOR, COLLECTOR])
        assert twice.status_code == 400
        stale = await c.put(
            "/api/v1/settings/logging",
            json={"revision": "stale", "destinations": []},
        )
    assert stale.status_code == 409


async def test_the_page_shows_each_destination_s_export_health(site: Site) -> None:
    async with site.client() as c:
        await save(c, [COLLECTOR])
        site.state.health.set("export:collector", Severity.ERROR, "log export fails")
        site.state.health.set("export:collector:behind", Severity.WARNING, "it is behind")
        site.state.health.set("config", Severity.ERROR, "not about export")
        site.state.health.set(
            "export:lease", Severity.WARNING, "about the lease, not a destination"
        )
        body = await logging(c)
    assert body["health"] == [
        {"destination": "collector", "severity": "error", "message": "log export fails"},
        {"destination": "collector", "severity": "warning", "message": "it is behind"},
    ]


# --- Test -----------------------------------------------------------------------------------


async def test_test_sends_one_record_whether_or_not_the_destination_is_saved(
    site: Site,
) -> None:
    # MCParr's own log is kept in the database as the server keeps it, to show the test record
    # never goes there.
    handler = DatabaseLogHandler(site.db, "server")
    root = std_logging.getLogger()
    root.addHandler(handler)
    previous = root.level
    root.setLevel(std_logging.INFO)
    try:
        await _test_sends_one_record(site)
    finally:
        root.removeHandler(handler)
        root.setLevel(previous)
    kept = [r.message for r in site.db.logs_after(0)]
    assert any("logging" in message for message in kept)
    # Sent directly, never kept in MCParr's own log, so no later export sends it again.
    assert not any("test message" in message for message in kept)


async def _test_sends_one_record(site: Site) -> None:
    async with tcp_collector() as collected, site.client() as c:
        destination = {"name": "collector", "host": "127.0.0.1", "port": collected.port}
        destination["transport"] = "tcp"
        response = await c.post("/api/v1/settings/logging/test", json={"destination": destination})
        assert response.json() == {"ok": True}
        await until(lambda: len(collected.lines()) == 1)
        await save(c, [destination])
        again = await c.post("/api/v1/settings/logging/test", json={"destination": destination})
        assert again.json() == {"ok": True}
        await until(lambda: len(collected.lines()) == 2)
        # Saved but switched off: still a Test of where it would send.
        await save(c, [{**destination, "enabled": False}])
        off = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": {**destination, "enabled": False}},
        )
        assert off.json() == {"ok": True}
        await until(lambda: len(collected.lines()) == 3)
    assert b"MCParr log export test message" in collected.data


async def test_a_failing_test_says_why_without_details(site: Site) -> None:
    destination = {"name": "down", "host": "127.0.0.1", "port": free_port(), "transport": "tcp"}
    async with site.client() as c:
        response = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": destination},
        )
    assert response.status_code == 200
    body = response.json()
    assert body["ok"] is False
    # One broad kind (#38): not "refused" rather than "timed out", which would say a port's state.
    assert body["error"] == "the collector could not be reached"


@pytest.mark.parametrize("ca", ["missing.pem", "not-a-certificate.pem", "folder"])
async def test_a_ca_file_that_cannot_be_used_reads_alike_however_it_fails(
    site: Site, tmp_path: Path, ca: str
) -> None:
    # #38: the error's type said whether the file existed.
    (tmp_path / "not-a-certificate.pem").write_text("not a certificate\n", encoding="ascii")
    (tmp_path / "folder").mkdir()
    destination = {
        "name": "tls",
        "host": "127.0.0.1",
        "port": free_port(),
        "transport": "tls",
        "tls_ca_file": str(tmp_path / ca),
    }
    async with site.client() as c:
        response = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": destination},
        )
    assert response.json() == {"ok": False, "error": "the CA certificate file cannot be used"}


@pytest.mark.parametrize(
    ("error", "said"),
    [
        (ssl.SSLCertVerificationError("certificate verify failed"), "the TLS connection failed"),
        (ssl.SSLError("wrong version number"), "the TLS connection failed"),
        (ConnectionRefusedError(), "the collector could not be reached"),
        (TimeoutError(), "the collector could not be reached"),
        (OSError(113, "No route to host"), "the collector could not be reached"),
        (anyio.EndOfStream(), "the collector could not be reached"),
    ],
)
def test_a_failed_probe_is_named_in_a_broad_kind(error: BaseException, said: str) -> None:
    assert probe_failure(error) == said


async def test_logging_tests_count_with_the_instances_tests(site: Site) -> None:
    site.state.tests = auth.RateLimiter(per_client=2, overall=100, window_seconds=600)
    destination = {"name": "down", "host": "127.0.0.1", "port": free_port(), "transport": "tcp"}
    body = {"destination": destination}
    async with site.client() as c:
        answers = [await c.post("/api/v1/settings/logging/test", json=body) for _ in "abc"]
    assert [a.status_code for a in answers] == [200, 200, 429]
    assert answers[2].json()["error"] == "too many tests; try again later"


async def test_a_logging_test_gives_its_slot_back_however_it_ends(
    site: Site, tmp_path: Path
) -> None:
    # A slot kept by a Test would refuse every later Test, logging or instance (#38).
    site.state.test_slots = InstanceTestSlots(size=1)
    unusable_ca = {**closed_local(), "transport": "tls", "tls_ca_file": str(tmp_path / "none")}
    async with site.client() as c:
        assert site.state.test_slots.take()
        busy = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": closed_local()},
        )
        assert busy.status_code == 429
        assert busy.headers["Retry-After"] == "5"
        site.state.test_slots.release()
        for destination in (unusable_ca, closed_local()):
            await confirmed_test(c, destination)
    assert site.state.test_slots.take()
    assert not site.state.test_slots.take()


def closed_local() -> dict[str, Any]:
    # A Test of it is refused at once, rather than waiting for an address that never answers.
    return {"name": "collector", "host": "127.0.0.1", "port": free_port(), "transport": "tcp"}


async def confirmed_test(c: httpx.AsyncClient, destination: dict[str, Any]) -> None:
    response = await c.post("/api/v1/settings/logging/test", json={"destination": destination})
    assert response.status_code == 200


async def test_a_bad_test_destination_is_refused(site: Site) -> None:
    async with site.client() as c:
        response = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": {"name": "x", "host": "not a host"}},
        )
    assert response.status_code == 400
    assert response.json()["error"].startswith("destination: host")


async def test_saving_log_destinations_is_logged_without_a_value(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(std_logging.INFO, logger="mcparr.web"):
        async with site.client() as c:
            assert (await save(c, [COLLECTOR])).status_code == 200
    [line] = [r.getMessage() for r in caplog.records if "were saved" in r.getMessage()]
    assert line == "the log export settings (the log destinations) were saved"
    assert str(COLLECTOR["host"]) not in caplog.text
