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
from mcparr.web import instances as inst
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


async def test_adding_a_destination_needs_the_password(site: Site) -> None:
    async with site.client() as c:
        missing = await save(c, [COLLECTOR])
        wrong = await save(c, [COLLECTOR], password="fake-wrong-password-0")
        for response in (missing, wrong):
            assert response.status_code == 403
            assert response.json()["password_required"] is True
        assert not (site.data_dir / CONFIG_FILE).exists()
        ok = await save(c, [COLLECTOR], password=PASSWORD)
    assert ok.status_code == 200
    [shown] = ok.json()["destinations"]
    assert shown["port"] is None
    assert shown["format"] == "rfc5424"
    # Only what differs from the defaults is written.
    assert saved(site) == [COLLECTOR]


async def test_changing_where_logs_go_needs_the_password_switching_off_does_not(
    site: Site,
) -> None:
    async with site.client() as c:
        assert (await save(c, [COLLECTOR], password=PASSWORD)).status_code == 200
        moved = await save(c, [{**COLLECTOR, "host": "198.51.100.7"}])
        assert moved.status_code == 403
        more = await save(c, [{**COLLECTOR, "activity": True, "port": 1514}])
        assert more.status_code == 403
        off = await save(c, [{**COLLECTOR, "enabled": False}])
        assert off.status_code == 200
        # Switching it back on sends logs again: the password is asked again.
        on = await save(c, [COLLECTOR])
        assert on.status_code == 403
        removed = await save(c, [])
        assert removed.status_code == 200
    assert saved(site) == []


async def test_an_unchanged_save_needs_no_password(site: Site) -> None:
    async with site.client() as c:
        await save(c, [COLLECTOR], password=PASSWORD)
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
        response = await save(c, [bad], password=PASSWORD)
    assert response.status_code == 400
    assert message in response.json()["error"]
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_a_name_used_twice_and_a_stale_page_are_refused(site: Site) -> None:
    async with site.client() as c:
        twice = await save(c, [COLLECTOR, COLLECTOR], password=PASSWORD)
        assert twice.status_code == 400
        stale = await c.put(
            "/api/v1/settings/logging",
            json={"revision": "stale", "destinations": [], "password": PASSWORD},
        )
    assert stale.status_code == 409


async def test_the_page_shows_each_destination_s_export_health(site: Site) -> None:
    async with site.client() as c:
        await save(c, [COLLECTOR], password=PASSWORD)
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


async def test_test_sends_one_record_and_needs_the_password_for_a_new_destination(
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
        refused = await c.post("/api/v1/settings/logging/test", json={"destination": destination})
        assert refused.status_code == 403
        assert refused.json()["password_required"] is True
        response = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": destination, "password": PASSWORD},
        )
        assert response.json() == {"ok": True}
        await until(lambda: len(collected.lines()) == 1)
        # Saved and enabled: tested again without the password.
        await save(c, [destination], password=PASSWORD)
        again = await c.post("/api/v1/settings/logging/test", json={"destination": destination})
        assert again.json() == {"ok": True}
        await until(lambda: len(collected.lines()) == 2)
        # Saved but switched off (which needs no password): the password is asked again.
        await save(c, [{**destination, "enabled": False}])
        off = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": {**destination, "enabled": False}},
        )
        assert off.status_code == 403
    assert b"MCParr log export test message" in collected.data


async def test_a_failing_test_says_why_without_details(site: Site) -> None:
    destination = {"name": "down", "host": "127.0.0.1", "port": free_port(), "transport": "tcp"}
    async with site.client() as c:
        response = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": destination, "password": PASSWORD},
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
            json={"destination": destination, "password": PASSWORD},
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
    body = {"destination": destination, "password": PASSWORD}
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
            json={"destination": closed_local(), "password": PASSWORD},
        )
        assert busy.status_code == 429
        assert busy.headers["Retry-After"] == "5"
        site.state.test_slots.release()
        for destination in (unusable_ca, closed_local()):
            await confirmed_test(c, destination)
    assert site.state.test_slots.take()
    assert not site.state.test_slots.take()


async def test_a_test_of_a_switched_off_destination_does_not_confirm_switching_it_on(
    site: Site,
) -> None:
    destination = closed_local()
    async with site.client() as c:
        await confirmed_test(c, {**destination, "enabled": False})
        response = await save(c, [destination])
    assert response.status_code == 403
    assert not (site.data_dir / CONFIG_FILE).exists()


def closed_local() -> dict[str, Any]:
    # A Test of it is refused at once, rather than waiting for an address that never answers.
    return {"name": "collector", "host": "127.0.0.1", "port": free_port(), "transport": "tcp"}


async def confirmed_test(c: httpx.AsyncClient, destination: dict[str, Any]) -> None:
    response = await c.post(
        "/api/v1/settings/logging/test", json={"destination": destination, "password": PASSWORD}
    )
    assert response.status_code == 200


async def test_a_save_of_the_destination_just_tested_needs_no_second_password(
    site: Site,
) -> None:
    # #38: the password was asked for the Test, then again for the Save.
    destination = closed_local()
    async with site.client() as c:
        await confirmed_test(c, destination)
        response = await save(c, [destination])
        assert response.status_code == 200
        # Used once: another new destination still asks.
        again = await save(c, [destination, {**destination, "name": "second"}])
    assert again.status_code == 403
    assert again.json()["password_required"] is True
    assert [d["name"] for d in saved(site)] == ["collector"]


async def test_a_wrong_password_is_refused_even_after_a_confirmed_test(site: Site) -> None:
    destination = closed_local()
    async with site.client() as c:
        await confirmed_test(c, destination)
        wrong = await save(c, [destination], password="not-the-password-0000")
        assert wrong.status_code == 403
        assert not (site.data_dir / CONFIG_FILE).exists()
        # The confirmation is still there for a Save that gives no password.
        assert (await save(c, [destination])).status_code == 200


@pytest.mark.parametrize(
    "changed", [{"host": "192.0.2.21"}, {"port": 1514}, {"tls_verify": False}, {"name": "other"}]
)
async def test_a_save_of_another_destination_still_needs_the_password(
    site: Site, changed: dict[str, Any]
) -> None:
    destination = closed_local()
    async with site.client() as c:
        await confirmed_test(c, destination)
        response = await save(c, [{**destination, **changed}])
    assert response.status_code == 403
    assert response.json()["password_required"] is True
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_a_test_confirms_only_its_own_session_and_only_for_a_while(site: Site) -> None:
    now = [1000.0]
    site.state.logging_confirmations = inst.TestConfirmations(clock=lambda: now[0])
    destination = closed_local()
    async with site.client() as c, site.client() as other:
        await confirmed_test(c, destination)
        assert (await save(other, [destination])).status_code == 403
        now[0] += inst.TEST_CONFIRMATION_SECONDS
        assert (await save(c, [destination])).status_code == 403
    assert not (site.data_dir / CONFIG_FILE).exists()


async def test_a_bad_test_destination_is_refused(site: Site) -> None:
    async with site.client() as c:
        response = await c.post(
            "/api/v1/settings/logging/test",
            json={"destination": {"name": "x", "host": "not a host"}, "password": PASSWORD},
        )
    assert response.status_code == 400
    assert response.json()["error"].startswith("destination: host")
