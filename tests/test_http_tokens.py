"""The check at /mcp with several tokens (#464): who is let in, what a client is told, what an open
stream and a session do when their token ends, the last use, health, and stdio."""

from __future__ import annotations

import contextlib
import json
import logging
import sqlite3
import time
from collections.abc import AsyncIterator, Mapping
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client
from test_http import INITIALIZE, MCP_HEADERS, Harness, _open_stream, load

from mcparr import cli
from mcparr.credentials import (
    CREDENTIAL_FILE,
    open_credential_file,
    read_credential_file,
    save_credential_file,
)
from mcparr.db import Database, DatabaseError
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.service import McpService
from mcparr.token_watch import TokenWatch
from mcparr.tokens import TokenSet, load_tokens, make_token, replace_default, revoke_token

pytestmark = pytest.mark.anyio

T0 = 1_800_000_000.0
HOUR = 3600.0
DAY = 86_400.0


class Clock:
    def __init__(self, now: float = T0) -> None:
        self.now = now

    def __call__(self) -> float:
        return self.now


class Setup(Harness):
    """A harness whose app has its own clock and the database for last use."""

    def __init__(self, data_dir: Path, *, token: bool = False) -> None:
        super().__init__(data_dir, {"http_transport": {"enabled": True}}, token=token)
        self.clock = Clock()
        self.db = Database(data_dir / "mcparr.db")
        self.app = HttpApp(self.service.server, lambda: self.runtime, None, self.db, self.clock)

    def reload(self) -> None:
        self.runtime = load(self.data_dir)

    @property
    def tokens(self) -> TokenSet:
        return load_tokens(
            self.data_dir, read_credential_file(self.data_dir / CREDENTIAL_FILE).mcp_token_sha256
        )

    def make(self, name: str, expires: float | None = None) -> str:
        value = make_token(self.data_dir, name, expires, now=T0)
        self.reload()
        return value

    def client(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app)
        return httpx.AsyncClient(transport=transport, base_url="http://localhost:9797")

    async def initialize(self, value: str) -> httpx.Response:
        async with self.client() as c:
            return await c.post(
                "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "authorization": f"Bearer {value}"}
            )


@pytest.fixture
async def setup(tmp_path: Path) -> AsyncIterator[Setup]:
    s = Setup(tmp_path)
    async with s.app.lifespan():
        yield s


def logged(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.name == "mcparr.http"]


# --- who is let in -----------------------------------------------------------------------------


async def test_every_token_on_the_list_is_let_in_and_a_data_directory_with_none_refuses_all(
    setup: Setup,
) -> None:
    async with setup.client() as c:
        assert (
            await c.post(
                "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "authorization": "Bearer x"}
            )
        ).status_code == 401
    values = [setup.make(name) for name in ("laptop", "phone", "work-desktop")]
    for value in values:
        assert (await setup.initialize(value)).status_code == 200
    assert (await setup.initialize(values[0] + "x")).status_code == 401


async def test_the_token_of_0_6_1_is_let_in_as_default_beside_named_ones(setup: Setup) -> None:
    default = replace_default(setup.data_dir)
    named = setup.make("laptop")
    assert (await setup.initialize(default)).status_code == 200
    assert (await setup.initialize(named)).status_code == 200


async def test_a_wrong_token_is_told_nothing_but_the_old_answer(setup: Setup) -> None:
    setup.make("laptop")
    response = await setup.initialize("fake-wrong-0000")
    assert response.status_code == 401
    assert response.text == "Bearer token required\n"
    assert response.headers["www-authenticate"] == 'Bearer realm="mcparr"'


async def test_a_revoked_token_gets_the_answer_of_a_wrong_one_and_the_log_says_what_is_known(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    gone = setup.make("laptop")
    setup.make("phone")
    revoke_token(setup.data_dir, "laptop")
    setup.reload()
    caplog.set_level(logging.WARNING, logger="mcparr.http")
    revoked = await setup.initialize(gone)
    wrong = await setup.initialize("fake-wrong-0000")
    assert (revoked.status_code, revoked.text) == (wrong.status_code, wrong.text)
    assert revoked.headers["www-authenticate"] == wrong.headers["www-authenticate"]
    # Only what the value itself says: it names a token that is not on the list. Not "revoked":
    # the hash is gone, so that cannot be known, and a name is not guessed from it.
    assert logged(caplog) == [
        "request refused: bearer token names a token that is not on the list",
        "request refused: bearer token missing or wrong",
    ]


async def test_an_expired_token_is_refused_with_a_clear_answer_at_the_boundary(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    value = setup.make("laptop", T0 + HOUR)
    caplog.set_level(logging.WARNING, logger="mcparr.http")
    setup.clock.now = T0 + HOUR - 1
    assert (await setup.initialize(value)).status_code == 200
    setup.clock.now = T0 + HOUR
    expired = await setup.initialize(value)
    assert expired.status_code == 401
    assert expired.text == "Bearer token expired\n"
    challenge = expired.headers["www-authenticate"]
    assert 'error="invalid_token"' in challenge
    assert "token expired" in challenge
    assert logged(caplog) == ["request refused: bearer token expired (laptop)"]


async def test_default_has_no_expiry_whatever_the_date(setup: Setup) -> None:
    default = replace_default(setup.data_dir)
    setup.reload()
    setup.clock.now = T0 + 10_000 * DAY
    assert (await setup.initialize(default)).status_code == 200


# --- the throttle: the log line, once a minute for each reason ----------------------------------


async def test_refusals_of_each_reason_are_logged_once_a_minute_with_a_count(
    setup: Setup, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr import http

    now = [1000.0]
    monkeypatch.setattr(setup.app, "_refused", http._RefusalLog(lambda: now[0]))
    value = setup.make("laptop", T0 + 1)
    setup.clock.now = T0 + 5
    caplog.set_level(logging.WARNING, logger="mcparr.http")
    for _ in range(4):
        await setup.initialize(value)
        await setup.initialize("fake-wrong-0000")
    now[0] += 61
    await setup.initialize(value)
    assert logged(caplog) == [
        "request refused: bearer token expired (laptop)",
        "request refused: bearer token missing or wrong",
        "request refused: bearer token expired (laptop) (and 3 more since the last such line)",
    ]


# --- an open stream ----------------------------------------------------------------------------


class Stream:
    """The helper of test_http, on this setup, for a given token."""

    def __init__(self, setup: Setup, value: str) -> None:
        self.setup = setup
        self.value = value

    async def run(self, change: Any, **options: Any) -> list[Any]:
        self.setup.token = self.value
        return await _open_stream(self.setup, change, **options)


async def test_an_open_stream_ends_when_its_named_token_is_revoked_and_others_go_on(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    mine, other = setup.make("laptop"), setup.make("phone")

    def revoke() -> None:
        revoke_token(setup.data_dir, "laptop")
        setup.reload()

    caplog.set_level(logging.WARNING, logger="mcparr.http")
    sent = await Stream(setup, mine).run(revoke)
    assert sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    assert logged(caplog) == [
        "request refused: bearer token revoked while a response was open (laptop)"
    ]
    # Another token's stream is not touched by the revocation.
    sent = await Stream(setup, other).run(lambda: None, ends=False)
    assert all(m.get("more_body", True) for m in sent)


async def test_an_open_stream_ends_when_its_token_expires(
    setup: Setup, caplog: pytest.LogCaptureFixture
) -> None:
    value = setup.make("laptop", T0 + HOUR)

    def later() -> None:
        setup.clock.now = T0 + HOUR

    caplog.set_level(logging.WARNING, logger="mcparr.http")
    sent = await Stream(setup, value).run(later)
    assert sent[-1]["more_body"] is False
    assert logged(caplog) == [
        "request refused: bearer token expired while a response was open (laptop)"
    ]


async def test_a_stream_whose_token_expired_before_it_began_to_answer_gets_the_clear_401(
    setup: Setup,
) -> None:
    value = setup.make("laptop", T0 + HOUR)
    setup.clock.now = T0 + HOUR - 1

    class Slow:
        async def handle_request(self, scope: Any, receive: Any, send: Any) -> None:
            setup.clock.now = T0 + HOUR
            await send({"type": "http.response.start", "status": 200, "headers": []})
            await send({"type": "http.response.body", "body": b"x", "more_body": True})

    setup.app.manager = Slow()  # type: ignore[assignment]
    sent: list[Any] = []

    async def receive() -> dict[str, Any]:
        await anyio.sleep_forever()
        raise AssertionError  # pragma: no cover

    async def send(message: Any) -> None:
        sent.append(message)

    headers = [(b"host", b"localhost:9797"), (b"authorization", f"Bearer {value}".encode())]
    scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": headers}
    with anyio.fail_after(5):
        await setup.app(scope, receive, send)
    assert sent[0]["status"] == 401
    assert (
        b"www-authenticate",
        b'Bearer realm="mcparr", error="invalid_token", error_description="token expired"',
    ) in sent[0]["headers"]


async def test_an_open_stream_ends_when_default_is_replaced(setup: Setup) -> None:
    value = replace_default(setup.data_dir)
    setup.reload()

    def replace() -> None:
        replace_default(setup.data_dir)
        setup.reload()

    sent = await Stream(setup, value).run(replace)
    assert sent[-1]["more_body"] is False


# --- sessions ----------------------------------------------------------------------------------


async def _post(
    setup: Setup, value: str, session: str | None, body: dict[str, Any]
) -> httpx.Response:
    headers = {**MCP_HEADERS, "authorization": f"Bearer {value}"}
    if session is not None:
        headers["mcp-session-id"] = session
    async with setup.client() as c:
        return await c.post("/mcp", json=body, headers=headers)


NOTIFIED = {"jsonrpc": "2.0", "method": "notifications/initialized"}


async def test_a_session_begun_with_one_token_is_refused_with_another_as_an_unknown_one_is(
    setup: Setup,
) -> None:
    a, b = setup.make("laptop"), setup.make("phone")
    opened = await setup.initialize(a)
    session = opened.headers["mcp-session-id"]
    assert (await _post(setup, a, session, NOTIFIED)).status_code == 202
    other = await _post(setup, b, session, NOTIFIED)
    unknown = await _post(setup, a, "0" * 32, NOTIFIED)
    # What the MCP library answers for a session it does not know, so a client begins a new one.
    assert (other.status_code, other.text) == (unknown.status_code, unknown.text)
    assert other.status_code == 404
    # The owner of the session still has it, and a new session under the other token opens.
    assert (await _post(setup, a, session, NOTIFIED)).status_code == 202
    assert (await setup.initialize(b)).status_code == 200


async def test_a_session_is_not_carried_on_when_default_is_replaced(setup: Setup) -> None:
    old = replace_default(setup.data_dir)
    setup.reload()
    session = (await setup.initialize(old)).headers["mcp-session-id"]
    new = replace_default(setup.data_dir)
    setup.reload()
    assert (await _post(setup, new, session, NOTIFIED)).status_code == 404
    assert (await _post(setup, old, session, NOTIFIED)).status_code == 401


async def test_after_a_restart_a_clients_old_session_gets_the_answer_it_got_before_this_release(
    tmp_path: Path,
) -> None:
    # Sessions live in memory: a new server has none, and the MCP library answers 404 for an id it
    # does not know, which tells a client to begin again. That is the same on 0.6.1, since the
    # library does it before and without this release's code; here it is checked with a token
    # that is on the list, as a client reconnecting by itself would send.
    first = Setup(tmp_path)
    value = first.make("laptop")
    async with first.app.lifespan():
        session = (await first.initialize(value)).headers["mcp-session-id"]
    second = Setup(tmp_path)
    async with second.app.lifespan():
        stale = await _post(second, value, session, NOTIFIED)
        assert stale.status_code == 404
        assert json.loads(stale.text)["error"]["message"] == "Session not found"
        # Beginning again works at once, with the same token.
        assert (await second.initialize(value)).status_code == 200


# --- last use ----------------------------------------------------------------------------------


async def _until(check: Any) -> None:
    with anyio.fail_after(10):
        while not check():
            await anyio.sleep(0.01)


async def test_last_use_is_written_once_a_minute_for_each_token(
    setup: Setup, monkeypatch: pytest.MonkeyPatch
) -> None:
    a, b = setup.make("laptop"), setup.make("phone")
    writes: list[tuple[str, float]] = []
    real = setup.db.touch_tokens

    def spy(uses: Mapping[str, float]) -> None:
        real(uses)
        writes.extend(uses.items())

    monkeypatch.setattr(setup.db, "touch_tokens", spy)
    for _ in range(40):
        await setup.initialize(a)
    await setup.initialize(b)
    await _until(lambda: len(writes) == 2)
    assert {w[1] for w in writes} == {T0}
    setup.clock.now = T0 + 59
    await setup.initialize(a)
    setup.clock.now = T0 + 61
    await setup.initialize(a)
    await _until(lambda: len(writes) == 3)
    assert writes[2][1] == T0 + 61
    ids = {t.name: t.id for t in setup.tokens.tokens}
    assert setup.db.token_last_used() == {ids["laptop"]: T0 + 61, ids["phone"]: T0}


async def test_a_refused_request_is_no_use(setup: Setup) -> None:
    setup.make("laptop", T0 + 1)
    value = setup.make("phone")
    setup.clock.now = T0 + 10
    await setup.initialize("fake-wrong-0000")
    await setup.initialize(value.replace("mcp_", "mcp_", 1) + "x")
    assert setup.db.token_last_used() == {}


async def test_a_failed_write_of_last_use_refuses_nothing_and_is_logged_once(
    setup: Setup, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    value = setup.make("laptop")
    attempts: list[float] = []

    def broken(uses: Mapping[str, float]) -> None:
        attempts.extend(uses.values())
        raise DatabaseError("database error: OperationalError SQLITE_BUSY")

    monkeypatch.setattr(setup.db, "touch_tokens", broken)
    caplog.set_level(logging.WARNING, logger="mcparr.http")
    for _ in range(5):
        assert (await setup.initialize(value)).status_code == 200
    await _until(lambda: len(attempts) == 1)
    await anyio.sleep(0.05)
    assert len(attempts) == 1  # not tried again before the minute is up
    assert logged(caplog) == ["the time a token was last used could not be written"]


async def test_a_stop_does_not_wait_for_a_write_of_last_use_stuck_on_a_locked_database(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The write waits up to BUSY_TIMEOUT_MS for the lock; the server's stop must not.
    setup = Setup(tmp_path)
    value = setup.make("laptop")
    started: list[float] = []
    real = setup.db.touch_tokens

    def entered(uses: Mapping[str, float]) -> None:
        started.append(time.monotonic())
        real(uses)

    monkeypatch.setattr(setup.db, "touch_tokens", entered)
    holder = sqlite3.connect(setup.db.path, isolation_level=None)
    try:
        started_at = time.monotonic()
        async with setup.app.lifespan():
            holder.execute("BEGIN IMMEDIATE")
            assert (await setup.initialize(value)).status_code == 200
            await _until(lambda: len(started) == 1)
            leaving = time.monotonic()
        stopped = time.monotonic() - leaving
        assert started_at < leaving
        assert stopped < 2.0, f"the stop waited {stopped:.1f} s for a locked database"
    finally:
        with contextlib.suppress(sqlite3.Error):
            holder.execute("ROLLBACK")
        holder.close()


# --- health, and what the assistant can learn --------------------------------------------------


def messages(health: Health) -> dict[str, str]:
    return {m.key: m.message for m in health.messages()}


def test_health_counts_expiring_and_expired_tokens_and_names_none(tmp_path: Path) -> None:
    s = Setup(tmp_path)
    s.make("laptop", T0 + 3 * DAY)
    s.make("old-phone", T0 + 10)
    s.make("work-desktop")
    health = Health()
    cli.transport_health(s.runtime, health, TokenWatch(s.data_dir), T0 + DAY)
    assert messages(health) == {
        "http:token-expiring": "1 bearer token expires within 14 days",
        "http:token-expired": "1 bearer token has expired",
    }
    cli.transport_health(s.runtime, health, TokenWatch(s.data_dir), T0 + 5 * DAY)
    assert messages(health) == {"http:token-expired": "2 bearer tokens have expired"}
    text = " ".join(messages(health).values())
    for token in s.tokens.tokens:
        assert token.name not in text
        assert token.id not in text


def test_no_usable_token_is_an_error_with_the_old_words_when_there_is_none(tmp_path: Path) -> None:
    s = Setup(tmp_path)
    health = Health()
    cli.transport_health(s.runtime, health, TokenWatch(s.data_dir), T0)
    assert messages(health) == {
        "http:token": "the HTTP transport is on but has no bearer token, so it refuses every "
        "client: run `mcparr token`"
    }
    s.make("laptop", T0 + 5)
    cli.transport_health(s.runtime, health, TokenWatch(s.data_dir), T0 + 10)
    assert messages(health)["http:token"].startswith(
        "the HTTP transport is on but has no bearer token that has not expired"
    )
    # Every token has expired: the one message says it, and no second one says "1 has expired".
    assert "http:token-expired" not in messages(health)
    assert "laptop" not in " ".join(messages(health).values())
    s.make("phone")
    cli.transport_health(s.runtime, health, TokenWatch(s.data_dir), T0 + 10)
    assert "http:token" not in messages(health)
    assert messages(health) == {"http:token-expired": "1 bearer token has expired"}


def test_the_token_messages_go_when_the_transport_is_off(tmp_path: Path) -> None:
    s = Setup(tmp_path)
    s.make("laptop", T0 + 5)
    health = Health()
    cli.transport_health(s.runtime, health, TokenWatch(s.data_dir), T0 + 10)
    assert messages(health)
    from test_http import write_config

    write_config(tmp_path, {"http_transport": {"enabled": False}})
    s.reload()
    cli.transport_health(s.runtime, health, TokenWatch(s.data_dir), T0 + 10)
    assert messages(health) == {}


async def test_stack_health_hands_the_assistant_counts_and_no_name_id_or_hash(
    tmp_path: Path,
) -> None:
    s = Setup(tmp_path)
    values = [s.make("laptop", T0 + DAY), s.make("work-desktop"), s.make("old-phone", T0 + 1)]
    health = Health()
    cli.transport_health(s.runtime, health, TokenWatch(s.data_dir), T0 + 10)
    service = McpService(
        runtime=s.runtime, kinds=FAKE_SERVICE_KINDS, db=Database(tmp_path / "t.db"), health=health
    )
    async with Client(service.server) as client:
        result = await client.call_tool("stack_health", {})
    text = json.dumps(result.model_dump(mode="json"))
    assert "1 bearer token expires within 14 days" in text
    secrets = [
        *values,
        *(t.id for t in s.tokens.tokens),
        *(t.sha256 for t in s.tokens.tokens),
    ]
    secrets += ["laptop", "work-desktop", "old-phone"]
    for secret in secrets:
        assert secret not in text


# --- stdio ------------------------------------------------------------------------------------


@contextlib.asynccontextmanager
async def closed_stdio() -> AsyncIterator[tuple[Any, Any]]:
    send_in, read = anyio.create_memory_object_stream[Any](0)
    write_out, receive_out = anyio.create_memory_object_stream[Any](10)
    async with read, write_out, receive_out:
        await send_in.aclose()
        yield read, write_out


async def test_a_stdio_process_neither_reads_nor_writes_the_token_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_credential_file(tmp_path, create=True)
    make_token(tmp_path, "laptop")
    replace_default(tmp_path)
    (tmp_path / "tokens.json").chmod(0o600)

    def token_files() -> dict[str, bytes]:
        names = ("credentials.json", "tokens.json", "tokens.lock")
        return {n: (tmp_path / n).read_bytes() for n in names if (tmp_path / n).exists()}

    before = token_files()
    assert set(before) == {"credentials.json", "tokens.json", "tokens.lock"}
    monkeypatch.setattr(cli, "stdio_server", closed_stdio)
    with anyio.fail_after(30):
        await cli.serve_stdio(tmp_path, kinds=FAKE_SERVICE_KINDS, env={})
    assert token_files() == before
    assert not list(tmp_path.glob(".credentials.*"))


async def test_a_stdio_process_starts_with_a_token_file_that_the_server_would_refuse(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    open_credential_file(tmp_path, create=True)
    (tmp_path / "tokens.json").write_text("not json")
    (tmp_path / "tokens.json").chmod(0o600)
    monkeypatch.setattr(cli, "stdio_server", closed_stdio)
    with anyio.fail_after(30):
        await cli.serve_stdio(tmp_path, kinds=FAKE_SERVICE_KINDS, env={})
    logged_lines = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    assert any("serving MCP over stdio" in line for line in logged_lines)


def test_the_tokens_are_read_apart_from_the_configuration(tmp_path: Path) -> None:
    # A reload of the whole configuration that fails keeps the old state, so the token file is
    # not a part of it: no fault in another file can keep a revoked token alive.
    open_credential_file(tmp_path, create=True)
    assert tmp_path / "tokens.json" not in load(tmp_path).watched


def test_a_data_directory_of_0_6_1_with_its_one_token_loads_as_default(tmp_path: Path) -> None:
    from mcparr.credentials import new_mcp_token

    credentials = open_credential_file(tmp_path, create=True)
    value, credentials = new_mcp_token(credentials)
    save_credential_file(tmp_path, credentials)
    tokens = TokenWatch(tmp_path).current
    assert [t.name for t in tokens.tokens] == ["default"]
    assert tokens.match(value, T0).token is not None
    assert not (tmp_path / "tokens.json").exists()
