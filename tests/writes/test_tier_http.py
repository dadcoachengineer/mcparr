"""Over HTTP: the tool list each tier gets, what a call of an action answers, what a change of
tier does to open streams, and that no bearer token can change one."""

from __future__ import annotations

import ast
import contextlib
import json
import re
import socket
import threading
from collections.abc import AsyncIterator, MutableMapping
from pathlib import Path
from typing import Any

import anyio
import httpx
import httpx2
import mcp_types as types
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.server import _streamable_http_modern
from sse_starlette.sse import EventSourceResponse
from test_http import INITIALIZE, MCP_HEADERS
from test_service import ARR, Setup, make_setup

import mcparr
from mcparr import cli
from mcparr.db import Database
from mcparr.http import HttpApp
from mcparr.service import McpService
from mcparr.token_watch import TokenWatch
from mcparr.tokens import (
    TokenSet,
    current_tokens,
    load_tokens,
    make_token,
    revoke_token,
    set_token_tier,
)
from mcparr.writes.classes import ActionClass, Effect, Tier
from writes.action_fixtures import action, register

pytestmark = pytest.mark.anyio

CONFIG: dict[str, Any] = {"instances": [ARR], "server": {"http_transport": {"enabled": True}}}
LOCAL = "fakearr_set_flag"
EXTERNAL = "fakearr_send_note"
DESTRUCTIVE = "fakearr_drop_item"
META = {
    "io.modelcontextprotocol/protocolVersion": "2026-07-28",
    "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
    "io.modelcontextprotocol/clientCapabilities": {},
}

# A call that names a preview's code: nothing is planned for it.
WITH_CODE = {"instance": "main", "confirm_token": "made-up-code"}


def specs() -> list[Any]:
    return [
        action(),
        action(name=EXTERNAL, cls=ActionClass.EXTERNAL, effects=frozenset({Effect.PROVIDER})),
        action(name=DESTRUCTIVE, cls=ActionClass.DESTRUCTIVE, idempotent=True),
    ]


def everything_on(instances: list[dict[str, Any]]) -> dict[str, Any]:
    """A ``writes`` section with every action of :func:`specs` switched on for each instance."""
    entry = {
        "local": True,
        "external": True,
        "destructive": True,
        "actions": {LOCAL: True, EXTERNAL: True, DESTRUCTIVE: True},
    }
    return {
        "enabled": True,
        "instances": {one.get("name", one["kind"]): entry for one in instances},
    }


@pytest.fixture
def switched_on(monkeypatch: pytest.MonkeyPatch) -> None:
    register(monkeypatch, *specs())
    monkeypatch.setitem(CONFIG, "writes", everything_on(CONFIG["instances"]))


class Server:
    """An app over a service with writes enabled, and one token of each of some tiers."""

    def __init__(
        self,
        data_dir: Path,
        config: dict[str, Any] = CONFIG,
        *,
        lease: bool = True,
        writes_enabled: bool = True,
    ) -> None:
        self.data_dir = data_dir
        self.setup: Setup = make_setup(data_dir, config)
        self.values: dict[str, str] = {}
        for tier in Tier:
            self.values[tier.value] = make_token(data_dir, tier.value)
            set_token_tier(data_dir, tier.value, tier)
        self.service = McpService(
            runtime=self.setup.service.runtime,
            kinds=FAKE_SERVICE_KINDS,
            db=self.setup.db,
            health=self.setup.health,
            transport=httpx.MockTransport(self.setup.net.handler),
            writes_enabled=writes_enabled,
        )
        if lease and writes_enabled:
            assert self.service.harness is not None
            assert self.service.harness.lease.acquire()
        self.watch = TokenWatch(data_dir)
        self.app = HttpApp(
            self.service.server, lambda: self.service.runtime, tokens=lambda: self.watch.current
        )

    def client(self) -> httpx.AsyncClient:
        transport = httpx.ASGITransport(app=self.app)
        return httpx.AsyncClient(transport=transport, base_url="http://localhost:9797")

    def headers(self, who: str) -> dict[str, str]:
        return {**MCP_HEADERS, "authorization": f"Bearer {self.values[who]}"}

    async def session(self, c: httpx.AsyncClient, who: str) -> dict[str, str]:
        headers = self.headers(who)
        started = await c.post("/mcp", json=INITIALIZE, headers=headers)
        assert started.status_code == 200, started.text
        headers["mcp-session-id"] = started.headers["mcp-session-id"]
        await c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
            headers=headers,
        )
        return headers


class Started(Server):
    """One that has recorded its change settings, as a server does at its start: no action is on
    before its switches are in the journal."""

    def __init__(self, data_dir: Path, config: dict[str, Any] = CONFIG, **options: Any) -> None:
        super().__init__(data_dir, config, **options)
        if self.service.change_log is not None:
            self.service.change_log.record(self.service.runtime.writes)


def message(response: httpx.Response) -> dict[str, Any]:
    assert response.status_code == 200, response.text
    data = [line[5:] for line in response.text.splitlines() if line.startswith("data:")]
    found: dict[str, Any] = json.loads(data[-1] if data else response.text)
    return found


async def ask(
    c: httpx.AsyncClient, headers: dict[str, str], method: str, **params: Any
) -> httpx.Response:
    body = {"jsonrpc": "2.0", "id": 2, "method": method, "params": params}
    return await c.post("/mcp", json=body, headers=headers)


async def listed(server: Server, who: str) -> httpx.Response:
    async with server.client() as c:
        return await ask(c, await server.session(c, who), "tools/list")


def names(response: httpx.Response) -> list[str]:
    return [tool["name"] for tool in message(response)["result"]["tools"]]


# --- the list ------------------------------------------------------------------------------------


async def test_each_tier_is_listed_the_actions_it_reaches(
    tmp_path: Path, switched_on: None
) -> None:
    server = Started(tmp_path)
    async with server.app.lifespan():
        answers = {tier.value: await listed(server, tier.value) for tier in Tier}
    reads = names(answers["read"])
    assert not {LOCAL, EXTERNAL, DESTRUCTIVE} & set(reads)
    assert names(answers["local"]) == [*reads, LOCAL]
    assert names(answers["external"]) == [*reads, LOCAL, EXTERNAL]
    assert names(answers["indexer"]) == [*reads, LOCAL, EXTERNAL]
    assert names(answers["destructive"]) == [*reads, LOCAL, EXTERNAL, DESTRUCTIVE]


async def test_a_read_token_gets_the_bytes_it_got_with_no_action_at_all(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a").mkdir()
    (tmp_path / "b").mkdir()
    (tmp_path / "c").mkdir()
    register(monkeypatch)
    server = Started(tmp_path / "a")
    async with server.app.lifespan():
        before = (await listed(server, "read")).content
    monkeypatch.undo()
    # With what ships, and then with an action of each class switched on.
    server = Started(tmp_path / "c")
    async with server.app.lifespan():
        assert (await listed(server, "read")).content == before
    register(monkeypatch, *specs())
    server = Started(tmp_path / "b", {**CONFIG, "writes": everything_on(CONFIG["instances"])})
    async with server.app.lifespan():
        assert (await listed(server, "read")).content == before


async def test_an_action_is_never_listed_as_read_only(tmp_path: Path, switched_on: None) -> None:
    server = Started(tmp_path)
    async with server.app.lifespan():
        tools = message(await listed(server, "destructive"))["result"]["tools"]
    hints = {t["name"]: t["annotations"] for t in tools}
    assert hints[LOCAL] == {
        "title": "Set a flag",
        "readOnlyHint": False,
        "destructiveHint": False,
        "idempotentHint": False,
        "openWorldHint": False,
    }
    assert hints[EXTERNAL]["openWorldHint"] is True
    assert hints[DESTRUCTIVE]["destructiveHint"] is True
    assert hints[DESTRUCTIVE]["idempotentHint"] is True


async def test_no_setting_switches_an_action_on_yet(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    register(monkeypatch, *specs())
    server = Started(tmp_path)
    async with server.app.lifespan():
        assert LOCAL not in names(await listed(server, "destructive"))


@pytest.mark.parametrize(
    "instances",
    [[{**ARR, "enabled": False}], [{"kind": "fakefile", "name": "logs"}]],
)
async def test_an_action_with_no_enabled_instance_of_its_service_is_not_listed(
    tmp_path: Path, switched_on: None, instances: list[dict[str, Any]]
) -> None:
    config = {**CONFIG, "instances": instances, "writes": everything_on(instances)}
    server = Started(tmp_path, config)
    async with server.app.lifespan():
        assert LOCAL not in names(await listed(server, "destructive"))


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_a_client_with_no_token_is_offered_no_action(
    tmp_path: Path, switched_on: None, mode: str
) -> None:
    server = Started(tmp_path)
    async with Client(server.service.server, mode=mode) as c:
        assert LOCAL not in [t.name for t in (await c.list_tools()).tools]
        answer = await c.call_tool(LOCAL, {})
    assert "is offered" in answer.model_dump_json()


# --- a call --------------------------------------------------------------------------------------


async def called(server: Server, who: str, name: str) -> str:
    async with server.client() as c:
        headers = await server.session(c, who)
        response = await ask(c, headers, "tools/call", name=name, arguments=WITH_CODE)
    result = message(response)["result"]
    assert result["isError"] is True
    return json.dumps(result).replace(name, "NAME")


@pytest.mark.parametrize(("who", "name"), [("read", LOCAL), ("external", DESTRUCTIVE)])
async def test_a_call_from_a_lower_tier_answers_exactly_as_an_unknown_name(
    tmp_path: Path, switched_on: None, who: str, name: str
) -> None:
    server = Started(tmp_path)
    async with server.app.lifespan():
        hidden = await called(server, who, name)
        unknown = await called(server, who, "fakearr_no_such")
    assert hidden == unknown
    second, first = server.setup.db.recent_activity()
    assert (first.tool, second.tool) == (name, "fakearr_no_such")
    assert (first.outcome, first.reason) == (second.outcome, second.reason)
    assert server.setup.net.requests == []


async def test_a_call_with_a_code_no_preview_gave_sends_nothing(
    tmp_path: Path, switched_on: None
) -> None:
    server = Started(tmp_path)
    async with server.app.lifespan():
        # never_plan and never_apply fail the test if either is called.
        answer = await called(server, "local", LOCAL)
    assert "NAME: This preview is no longer valid. This call sent nothing." in answer
    [entry] = server.setup.db.recent_activity()
    assert (entry.tool, entry.outcome, entry.token_name) == (LOCAL, "refused", "local")
    assert server.setup.net.requests == []


@pytest.mark.parametrize(
    ("before", "after", "offered"),
    [(Tier.DESTRUCTIVE, Tier.READ, False), (Tier.READ, Tier.LOCAL, True)],
)
async def test_a_session_follows_the_tier_of_the_moment(
    tmp_path: Path, switched_on: None, before: Tier, after: Tier, offered: bool
) -> None:
    server = Started(tmp_path)
    async with server.app.lifespan(), server.client() as c:
        set_token_tier(tmp_path, "local", before)
        headers = await server.session(c, "local")
        set_token_tier(tmp_path, "local", after)
        assert (LOCAL in names(await ask(c, headers, "tools/list"))) is offered
        answer = await ask(c, headers, "tools/call", name=LOCAL, arguments=WITH_CODE)
    expected = "This preview is no longer valid." if offered else "is offered"
    assert expected in json.dumps(message(answer))


async def modern(server: Server, who: str, method: str, **params: Any) -> dict[str, Any]:
    """One 2026-07-28 request: no session, the client's details in ``_meta``."""
    headers = {**server.headers(who), "mcp-protocol-version": "2026-07-28", "mcp-method": method}
    if "name" in params:
        headers["mcp-name"] = params["name"]
    params["_meta"] = META
    async with server.client() as c:
        response = await ask(c, headers, method, **params)
    found: dict[str, Any] = message(response)["result"]
    return found


async def test_a_2026_07_28_request_is_listed_and_answered_by_its_tokens_tier(
    tmp_path: Path, switched_on: None
) -> None:
    server = Started(tmp_path)
    async with server.app.lifespan():
        lists = {w: await modern(server, w, "tools/list") for w in ("read", "local")}
        low = await modern(server, "read", "tools/call", name=LOCAL, arguments=WITH_CODE)
        high = await modern(server, "local", "tools/call", name=LOCAL, arguments=WITH_CODE)
    assert LOCAL not in [t["name"] for t in lists["read"]["tools"]]
    assert LOCAL in [t["name"] for t in lists["local"]["tools"]]
    # A list is for the token that asked: no cache may give it to another.
    assert lists["local"]["cacheScope"] == "private"
    assert "is offered" in json.dumps(low)
    assert "This preview is no longer valid." in json.dumps(high)
    assert server.setup.net.requests == []


# --- open streams --------------------------------------------------------------------------------


class Stream:
    """The GET event stream of a session, read message by message as the app sends it."""

    def __init__(self) -> None:
        self.sent: list[MutableMapping[str, Any]] = []
        self.started = anyio.Event()
        self.ended = anyio.Event()

    async def run(self, app: HttpApp, headers: dict[str, str]) -> None:
        asked = False

        async def receive() -> dict[str, Any]:
            nonlocal asked
            if not asked:
                asked = True
                return {"type": "http.request", "body": b"", "more_body": False}
            await anyio.sleep_forever()
            raise AssertionError  # pragma: no cover

        async def send(message: MutableMapping[str, Any]) -> None:
            self.sent.append(message)
            self.started.set()

        scope = {
            "type": "http",
            "method": "GET",
            "path": "/mcp",
            "query_string": b"",
            "headers": [(b"host", b"localhost:9797")]
            + [(k.encode(), v.encode()) for k, v in headers.items()],
        }
        await app(scope, receive, send)
        self.ended.set()

    @property
    def body(self) -> bytes:
        return b"".join(m.get("body", b"") for m in self.sent[1:])


@pytest.fixture
def fast_pings(monkeypatch: pytest.MonkeyPatch) -> None:
    """A quiet stream ends at its next ping: every 15 seconds, so shortened here for both eras."""
    monkeypatch.setattr(EventSourceResponse, "DEFAULT_PING_INTERVAL", 0.05)
    monkeypatch.setattr(_streamable_http_modern, "_SSE_PING_INTERVAL", 0.05)


@pytest.mark.parametrize(("before", "after"), [(Tier.LOCAL, Tier.READ), (Tier.READ, Tier.LOCAL)])
async def test_a_change_of_tier_tells_the_stream_the_list_changed_and_ends_it(
    tmp_path: Path, fast_pings: None, before: Tier, after: Tier
) -> None:
    server = Started(tmp_path)
    set_token_tier(tmp_path, "local", before)
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, "local")
        async with anyio.create_task_group() as tasks:
            mine, again = Stream(), Stream()
            tasks.start_soon(mine.run, server.app, headers)
            with anyio.fail_after(10):
                await mine.started.wait()
                set_token_tier(tmp_path, "local", after)
                await mine.ended.wait()
            assert mine.body.count(b'"method":"notifications/tools/list_changed"') == 1
            assert mine.body.endswith(b"}\r\n\r\n")
            assert mine.sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
            # The session goes on: its client opens a new stream, which stays.
            tasks.start_soon(again.run, server.app, headers)
            with anyio.fail_after(10):
                await again.started.wait()
            await anyio.sleep(0.3)
            assert again.sent[0]["status"] == 200
            assert not again.ended.is_set()
            assert b"list_changed" not in again.body
            tasks.cancel_scope.cancel()


async def test_another_tokens_tier_leaves_a_stream_open(tmp_path: Path, fast_pings: None) -> None:
    server = Started(tmp_path)
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, "read")
        async with anyio.create_task_group() as tasks:
            mine = Stream()
            tasks.start_soon(mine.run, server.app, headers)
            with anyio.fail_after(10):
                await mine.started.wait()
            set_token_tier(tmp_path, "local", Tier.READ)
            await anyio.sleep(0.3)
            assert not mine.ended.is_set()
            tasks.cancel_scope.cancel()


async def test_a_revoked_token_is_told_of_no_change(tmp_path: Path, fast_pings: None) -> None:
    server = Started(tmp_path)
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, "local")
        async with anyio.create_task_group() as tasks:
            mine = Stream()
            tasks.start_soon(mine.run, server.app, headers)
            with anyio.fail_after(10):
                await mine.started.wait()
                revoke_token(tmp_path, "local")
                await mine.ended.wait()
    assert b"list_changed" not in mine.body


class Scripted:
    """Stands in for the MCP session manager: an event stream of the bodies given, the tier of
    the token ``local`` changed after ``before`` of them."""

    def __init__(self, data_dir: Path, bodies: list[bytes], before: int) -> None:
        self.data_dir = data_dir
        self.bodies = bodies
        self.before = before

    async def handle_request(self, scope: Any, receive: Any, send: Any) -> None:
        headers = [(b"content-type", b"text/event-stream")]
        for number, body in enumerate([None, *self.bodies]):
            if number == self.before:
                set_token_tier(self.data_dir, "local", Tier.READ)
            if body is None:
                await send({"type": "http.response.start", "status": 200, "headers": headers})
            else:
                await send({"type": "http.response.body", "body": body, "more_body": True})
        await send({"type": "http.response.body", "body": b"", "more_body": False})


def acknowledged(**asked: bool) -> bytes:
    params = {"notifications": asked, "_meta": {"io.modelcontextprotocol/subscriptionId": 7}}
    method = "notifications/subscriptions/acknowledged"
    data = json.dumps({"jsonrpc": "2.0", "method": method, "params": params})
    return f"event: message\r\ndata: {data}\r\n\r\n".encode()


PING = b": ping\r\n\r\n"
CHANGED = b"notifications/tools/list_changed"


async def scripted(tmp_path: Path, method: str, bodies: list[bytes], before: int) -> bytes:
    server = Started(tmp_path)
    async with server.app.lifespan():
        server.app.manager = Scripted(tmp_path, bodies, before)  # type: ignore[assignment]
        async with server.client() as c:
            response = await c.request(method, "/mcp", headers=server.headers("local"))
    assert response.status_code == 200
    return response.content


# ``before`` counts the messages sent under the old tier: 0 is before the response starts.
@pytest.mark.parametrize("before", [0, 1])
async def test_a_get_stream_opened_as_the_tier_changes_is_told_and_ended(
    tmp_path: Path, before: int
) -> None:
    body = await scripted(tmp_path, "GET", [PING, PING], before)
    assert body.count(CHANGED) == 1
    assert b"ping" not in body


@pytest.mark.parametrize("before", [0, 1])
async def test_a_subscription_acknowledged_around_the_change_is_told_and_ended(
    tmp_path: Path, before: int
) -> None:
    body = await scripted(tmp_path, "POST", [acknowledged(toolsListChanged=True), PING], before)
    assert b"acknowledged" in body
    assert body.count(CHANGED) == 1
    assert b'"io.modelcontextprotocol/subscriptionId":7' in body
    assert b"ping" not in body


async def test_a_subscription_to_something_else_is_ended_and_told_of_no_list(
    tmp_path: Path,
) -> None:
    body = await scripted(tmp_path, "POST", [acknowledged(promptsListChanged=True), PING], 2)
    assert b"acknowledged" in body
    assert CHANGED not in body
    assert b"ping" not in body


async def test_any_other_response_is_sent_in_full(tmp_path: Path) -> None:
    body = await scripted(tmp_path, "POST", [PING, b"data: the answer\r\n\r\n"], 1)
    assert body == PING + b"data: the answer\r\n\r\n"


@pytest.mark.parametrize("era", ["handshake", "2026-07-28"])
@pytest.mark.parametrize("change", ["raised", "lowered", "revoked"])
async def test_a_call_in_progress_is_answered_across_a_change_of_tier(
    tmp_path: Path, fast_pings: None, monkeypatch: pytest.MonkeyPatch, era: str, change: str
) -> None:
    running, release = anyio.Event(), anyio.Event()
    original = McpService._run_called

    async def held(self: McpService, *args: Any) -> Any:
        running.set()
        await release.wait()
        return await original(self, *args)

    monkeypatch.setattr(McpService, "_run_called", held)
    server = Started(tmp_path)
    set_token_tier(tmp_path, "local", Tier.READ if change == "raised" else Tier.LOCAL)
    answers: list[httpx.Response] = []
    async with server.app.lifespan(), server.client() as c:
        if era == "handshake":
            headers = await server.session(c, "local")
            params: dict[str, Any] = {}
        else:
            headers = {
                **server.headers("local"),
                "mcp-protocol-version": "2026-07-28",
                "mcp-method": "tools/call",
                "mcp-name": "stack_health",
            }
            params = {"_meta": META}

        async def call() -> None:
            answers.append(
                await ask(c, headers, "tools/call", name="stack_health", arguments={}, **params)
            )

        async with anyio.create_task_group() as tasks:
            tasks.start_soon(call)
            with anyio.fail_after(10):
                await running.wait()
            if change == "revoked":
                revoke_token(tmp_path, "local")
            else:
                set_token_tier(tmp_path, "local", Tier.LOCAL if change == "raised" else Tier.READ)
            # Long enough for pings, each of which looks at the token.
            await anyio.sleep(0.3)
            release.set()
    [response] = answers
    if change == "revoked":
        assert '"result"' not in response.text
    else:
        assert message(response)["result"]["isError"] is False


def free_port() -> int:
    with socket.create_server(("127.0.0.1", 0)) as free:
        port: int = free.getsockname()[1]
    return port


@contextlib.asynccontextmanager
async def running(tmp_path: Path) -> AsyncIterator[str]:
    """``mcparr``'s own server, on a port of this machine."""
    port = free_port()
    (tmp_path / "config.yaml").write_text(
        f"server: {{port: {port}, http_transport: {{enabled: true}}}}\n", encoding="utf-8"
    )
    stop = anyio.Event()
    url = f"http://localhost:{port}/mcp"
    async with anyio.create_task_group() as group:
        group.start_soon(
            lambda: cli.serve_http(tmp_path, kinds=FAKE_SERVICE_KINDS, env={}, stop=stop)
        )
        with anyio.fail_after(30):
            while True:
                try:
                    async with httpx.AsyncClient() as probe:
                        await probe.get(url)
                    break
                except httpx.ConnectError:
                    await anyio.sleep(0.05)
        try:
            yield url
        finally:
            stop.set()


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_a_new_token_is_taken_while_the_first_prune_is_reading_the_tokens(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    """At start the prune reads the tokens in a worker thread. A client's first request that
    comes in the middle of that read is judged by the files as they are, not by the list of
    before."""
    made, reading, release = threading.Event(), threading.Event(), threading.Event()
    loop = threading.get_ident()
    prune = Database.prune

    def pruned_after_the_token_is_made(self: Database, **keep: Any) -> Any:
        assert made.wait(20)
        return prune(self, **keep)

    def read_and_wait(data_dir: Path, digest: str | None) -> TokenSet:
        found = load_tokens(data_dir, digest)
        if threading.get_ident() != loop and made.is_set() and not reading.is_set():
            reading.set()
            assert release.wait(20)
        return found

    monkeypatch.setattr(Database, "prune", pruned_after_the_token_is_made)
    monkeypatch.setattr("mcparr.token_watch.load_tokens", read_and_wait)
    async with running(tmp_path) as url:
        try:
            value = make_token(tmp_path, "laptop")
            made.set()
            assert await anyio.to_thread.run_sync(reading.wait, 20)
            http = httpx2.AsyncClient(headers={"authorization": f"Bearer {value}"}, timeout=30)
            transport = streamable_http_client(url, http_client=http)
            with anyio.fail_after(30):
                async with http, Client(transport, mode=mode) as client:
                    assert (await client.list_tools()).tools
            assert not release.is_set()  # the request did not wait for the read
        finally:
            made.set()
            release.set()


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_a_client_of_either_era_hears_that_the_list_changed(
    tmp_path: Path, fast_pings: None, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    opened = anyio.Event()
    serve = HttpApp._serve_mcp

    async def seen(self: HttpApp, scope: Any, receive: Any, send: Any, admitted: Any) -> None:
        async def watched(sent: MutableMapping[str, Any]) -> None:
            await send(sent)
            if scope["method"] == "GET" and sent["type"] == "http.response.start":
                opened.set()

        await serve(self, scope, receive, watched, admitted)

    monkeypatch.setattr(HttpApp, "_serve_mcp", seen)
    async with running(tmp_path) as url:
        value = make_token(tmp_path, "laptop")
        heard = anyio.Event()

        async def note(message: object) -> None:
            if isinstance(message, types.ToolListChangedNotification):
                heard.set()

        http = httpx2.AsyncClient(headers={"authorization": f"Bearer {value}"}, timeout=30)
        transport = streamable_http_client(url, http_client=http)
        with anyio.fail_after(30):
            async with http, Client(transport, mode=mode, message_handler=note) as client:
                await client.list_tools()
                if mode == "legacy":
                    await opened.wait()  # the client's event stream
                    set_token_tier(tmp_path, "laptop", Tier.LOCAL)
                    await heard.wait()
                else:
                    async with client.listen(tools_list_changed=True) as subscription:
                        set_token_tier(tmp_path, "laptop", Tier.LOCAL)
                        event = await anext(aiter(subscription))
                        assert type(event).__name__ == "ToolsListChanged"
                        # And the stream it came on ends.
                        with pytest.raises(Exception, match="ubscription"):
                            await anext(aiter(subscription))


# --- R7: no bearer token changes a tier ----------------------------------------------------------


def test_only_the_signed_in_interface_gives_a_level() -> None:
    """The two functions that can write a tier have one caller each that may: the interface's
    routes. ``mcparr token make`` uses the second and names no tier. No tool reaches either."""
    source = Path(mcparr.__file__).parent
    texts = {p.relative_to(source).as_posix(): p.read_text("utf-8") for p in source.rglob("*.py")}

    def users(name: str) -> set[str]:
        return {path for path, text in texts.items() if re.search(rf"\b{name}\b", text)}

    def route(name: str) -> str:
        return texts["web/api.py"].split(f"async def {name}(")[1].split("\nasync def ")[0]

    assert users("set_token_tier") == users("new_token_id") == {"tokens.py", "web/api.py"}
    assert users("make_token") == {"tokens.py", "web/api.py", "token_cli.py"}
    for name, where in (("set_token_tier", "_set_tier"), ("make_token", "_make_token")):
        assert len(re.findall(rf"\b{name}\b", texts["web/api.py"])) == 1
        assert f"tokens_mod.{name}" in route(where)
    nodes = list(ast.walk(ast.parse(texts["token_cli.py"])))
    named = [node for node in nodes if isinstance(node, ast.Name) and node.id == "make_token"]
    made = [node for node in nodes if isinstance(node, ast.Call) and node.func in named]
    assert len(named) == len(made) == 1
    # The import and the one call: no other way to it, such as through the module.
    assert len(re.findall(r"\bmake_token\b", texts["token_cli.py"])) == 2
    assert [keyword.arg for keyword in made[0].keywords] == ["now"]
    assert len(made[0].args) == 3


async def test_no_tool_and_no_route_lets_a_bearer_token_change_a_tier(
    tmp_path: Path, switched_on: None
) -> None:
    server = Started(tmp_path)
    before = current_tokens(tmp_path)
    async with server.app.lifespan(), server.client() as c:
        headers = await server.session(c, "destructive")
        for tool in message(await ask(c, headers, "tools/list"))["result"]["tools"]:
            assert not {"tier", "token"} & set(tool["inputSchema"].get("properties", {}))
        for name in ("set_token_tier", "mcparr_token_tier"):
            answer = await ask(
                c, headers, "tools/call", name=name, arguments={"name": "read", "tier": "local"}
            )
            assert message(answer)["result"]["isError"] is True
    assert current_tokens(tmp_path) == before
