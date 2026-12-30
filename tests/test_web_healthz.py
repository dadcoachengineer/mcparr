"""``/healthz``: up or down for an uptime monitor, without a login, and nothing else (#675)."""

from __future__ import annotations

import logging
import sqlite3
import threading
from pathlib import Path

import anyio
import httpx
import pytest
from test_web_api import Site

from mcparr.applog import CoalescedLog
from mcparr.db import Database
from mcparr.health import Severity
from mcparr.web import healthz

pytestmark = pytest.mark.anyio

UP = (200, b'{"status":"ok"}')
DOWN = (503, b'{"status":"unhealthy"}')


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


@pytest.fixture
def always_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """No result is given twice."""
    monkeypatch.setattr(healthz, "RESULT_SECONDS", 0.0)


async def ask(site: Site, path: str = "/healthz") -> tuple[int, bytes]:
    async with site.client(origin=None) as c:
        response = await c.get(path)
    return response.status_code, response.content


def count_reads(monkeypatch: pytest.MonkeyPatch) -> list[float]:
    reads: list[float] = []
    real = Database.check_readable

    def counted(self: Database, *, busy: float) -> None:
        reads.append(busy)
        real(self, busy=busy)

    monkeypatch.setattr(Database, "check_readable", counted)
    return reads


@pytest.mark.usefixtures("always_read")
async def test_up_needs_no_login_or_token_and_logs_nothing(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG, "mcparr.web"):
        assert await ask(site) == UP
        site.admin()
        assert await ask(site) == UP
    assert [r.getMessage() for r in caplog.records if r.name == "mcparr.web"] == []


async def test_up_with_mcp_over_http_switched_off(tmp_path: Path) -> None:
    site = Site(tmp_path, {"http_transport": {"enabled": False}})
    assert await ask(site) == UP


async def test_a_head_request_gets_the_status(site: Site) -> None:
    async with site.client(origin=None) as c:
        assert (await c.head("/healthz")).status_code == 200


async def test_it_follows_the_url_base(tmp_path: Path) -> None:
    site = Site(tmp_path, {"url_base": "/mcparr"})
    assert await ask(site, "/mcparr/healthz") == UP
    assert (await ask(site))[0] == 404


@pytest.mark.usefixtures("always_read")
async def test_the_answer_shows_nothing_but_up_or_down(site: Site) -> None:
    """The same headers up and down, each of them known: no cookie, no server, no version."""
    async with site.client(origin=None) as c:
        up = await c.get("/healthz")
        site.db.path = site.data_dir / "gone" / "mcparr.db"
        down = await c.get("/healthz")
    assert (up.status_code, up.content) == UP
    assert (down.status_code, down.content) == DOWN
    for response in (up, down):
        assert set(response.headers) == {
            "content-length",
            "content-type",
            "cache-control",
            "content-security-policy",
            "x-content-type-options",
            "x-frame-options",
            "referrer-policy",
            "cross-origin-opener-policy",
            "cross-origin-resource-policy",
        }
        assert response.headers["cache-control"] == "no-store"


async def test_the_allowlists_apply(site: Site) -> None:
    async with site.client(host="evil.example", origin=None) as c:
        assert (await c.get("/healthz")).status_code == 403
    async with site.client(origin="http://evil.example") as c:
        assert (await c.get("/healthz")).status_code == 403


async def test_it_changes_nothing_and_takes_no_other_method(site: Site) -> None:
    async with site.client() as c:
        for method in ("POST", "PUT", "PATCH", "DELETE"):
            assert (await c.request(method, "/healthz", json={})).status_code in (404, 405)


async def test_the_built_interface_does_not_hide_it(tmp_path: Path) -> None:
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<!doctype html><title>MCParr</title>")
    (tmp_path / "data").mkdir()
    assert await ask(Site(tmp_path / "data", static_dir=static)) == UP


@pytest.mark.usefixtures("always_read")
async def test_a_missing_database_is_down_and_is_not_made(
    site: Site, caplog: pytest.LogCaptureFixture
) -> None:
    site.db.path = site.data_dir / "other.db"
    with caplog.at_level(logging.WARNING, "mcparr.web"):
        assert await ask(site) == DOWN
        assert await ask(site) == DOWN
    assert not site.db.path.exists()
    lines = [r.getMessage() for r in caplog.records]
    assert lines == ["health check failed: database error: OperationalError SQLITE_CANTOPEN"]


@pytest.mark.usefixtures("always_read")
async def test_a_damaged_or_foreign_file_is_down(site: Site) -> None:
    site.db.path = site.data_dir / "damaged.db"
    site.db.path.write_bytes(b"not a database, though long enough to be read as one" * 100)
    assert await ask(site) == DOWN
    site.db.path = site.data_dir / "foreign.db"
    with sqlite3.connect(site.db.path) as conn:
        conn.execute("CREATE TABLE other (x)")
    conn.close()
    assert await ask(site) == DOWN


async def test_a_path_with_characters_of_a_url_is_read(tmp_path: Path) -> None:
    folder = tmp_path / "a?mode=memory#b %41"
    folder.mkdir()
    assert await ask(Site(folder)) == UP


@pytest.mark.usefixtures("always_read")
async def test_a_locked_database_is_down_until_it_is_free(site: Site) -> None:
    site.db.path = site.data_dir / "locked.db"
    holder = sqlite3.connect(site.db.path, isolation_level=None)
    try:
        holder.execute("CREATE TABLE meta (key, value)")
        holder.execute("BEGIN EXCLUSIVE")
        assert await ask(site) == DOWN
        holder.execute("COMMIT")
        assert await ask(site) == UP
    finally:
        holder.close()


@pytest.mark.usefixtures("always_read")
async def test_a_long_write_is_not_down(site: Site) -> None:
    with site.db.transaction() as conn:
        conn.execute("INSERT INTO meta (key, value) VALUES ('x', '1')")
        assert await ask(site) == UP


async def test_requests_share_a_result(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = count_reads(monkeypatch)
    answers: list[tuple[int, bytes]] = []

    async def one() -> None:
        answers.append(await ask(site))

    async with anyio.create_task_group() as tasks:
        for _ in range(20):
            tasks.start_soon(one)
    assert answers == [UP] * 20
    assert len(reads) == 1


async def test_a_result_of_down_is_shared_too(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    reads = count_reads(monkeypatch)
    there = site.db.path
    site.db.path = site.data_dir / "gone.db"
    assert await ask(site) == DOWN
    site.db.path = there
    assert await ask(site) == DOWN
    assert len(reads) == 1


async def test_other_slow_work_in_threads_does_not_hold_it_up(site: Site) -> None:
    others = anyio.to_thread.current_default_thread_limiter()
    before, others.total_tokens = others.total_tokens, 1
    try:
        async with others:
            assert await ask(site) == UP
    finally:
        others.total_tokens = before


async def test_a_result_is_read_anew_when_it_is_old(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [100.0]

    class Clock:
        monotonic = staticmethod(lambda: now[0])

    monkeypatch.setattr(healthz, "time", Clock)
    assert await ask(site) == UP
    site.db.path = site.data_dir / "gone.db"
    now[0] += healthz.RESULT_SECONDS - 0.1
    assert await ask(site) == UP
    now[0] += 0.2
    assert await ask(site) == DOWN


@pytest.mark.usefixtures("always_read")
async def test_a_read_that_hangs_is_down_and_holds_one_thread(
    site: Site, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr(healthz, "ANSWER_SECONDS", 0.05)
    release, ended = threading.Event(), threading.Event()
    reads: list[int] = []
    waiting: list[int] = []
    real_read = healthz.HealthCheck._read

    def read(self: healthz.HealthCheck) -> bool:
        waiting.append(1)
        try:
            return real_read(self)
        finally:
            waiting.pop()

    monkeypatch.setattr(healthz.HealthCheck, "_read", read)
    real = Database.check_readable

    def hangs(self: Database, *, busy: float) -> None:
        reads.append(1)
        release.wait(30)
        real(self, busy=busy)

    monkeypatch.setattr(Database, "check_readable", hangs)
    real_say = CoalescedLog.__call__

    def say(self: CoalescedLog, message: str) -> None:
        real_say(self, message)
        ended.set()

    monkeypatch.setattr(CoalescedLog, "__call__", say)
    with caplog.at_level(logging.WARNING, "mcparr.web"):
        try:
            for _ in range(5):
                assert await ask(site) == DOWN
            assert len(reads) == 1
            # The later reads gave up and wait for nothing: only the first is still there.
            with anyio.fail_after(30):
                while len(waiting) > 1:
                    await anyio.sleep(0.01)
        finally:
            release.set()
        assert await anyio.to_thread.run_sync(ended.wait, 30)
    assert [r.getMessage() for r in caplog.records] == [
        "health check failed: the database took too long to answer"
    ]
    monkeypatch.setattr(healthz, "ANSWER_SECONDS", 30.0)
    # The read that hung has ended or is about to: the next one that finds its place free is up.
    with anyio.fail_after(30):
        while await ask(site) != UP:
            await anyio.sleep(0.01)


async def test_a_health_message_is_not_down_and_is_not_shown(site: Site) -> None:
    """Such as the one for a config.yaml that cannot be applied: the last good one is in use."""
    site.health.set("config", Severity.ERROR, "the configuration could not be applied")
    assert await ask(site) == UP


async def test_no_request_is_sent_to_an_app(site: Site, monkeypatch: pytest.MonkeyPatch) -> None:
    async def refuse(*args: object, **kwargs: object) -> httpx.Response:
        raise AssertionError("a request was sent")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", refuse)
    assert await ask(site) == UP
