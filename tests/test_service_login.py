"""A kind that logs in, end to end: tools, stack_health and the Test button share one store (R1)."""

from __future__ import annotations

import contextlib
import dataclasses
import io
import json
import logging
import sqlite3
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr import cli
from mcparr.applog import configure_logging
from mcparr.cli import tool_names, web_state
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.logins import credential_hmac
from mcparr.runtime import Runtime, carry_changed, load_runtime
from mcparr.safety.redact import HeldSecrets, hold_for_process
from mcparr.service import McpService
from mcparr.web import auth
from mcparr.web import instances as inst
from mcparr.web.api import build_api

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.20:8080"
ENV = {"QBT_USER": "fake-user", "QBT_PASS": "fake-password-0000"}
KINDS = {"qbittorrent": QBITTORRENT}
LOGIN = "/api/v2/auth/login"
INSTANCE = {
    "kind": "qbittorrent",
    "name": "qbt",
    "url": URL,
    "credential": {"username": {"env": "QBT_USER"}, "password": {"env": "QBT_PASS"}},
}

type Answer = Callable[[httpx.Request], httpx.Response]


def ok(_: httpx.Request) -> httpx.Response:
    return httpx.Response(200, text="Ok.", headers={"set-cookie": "SID=fake-session-0000"})


class Net:
    def __init__(self, login: Answer = ok) -> None:
        self.login = login
        self.requests: list[httpx.Request] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if request.url.path == LOGIN:
            return self.login(request)
        if request.url.path == "/api/v2/app/version":
            return httpx.Response(200, text="v5.1.0")
        if request.url.path == "/api/v2/transfer/info":
            return httpx.Response(200, json={"connection_status": "connected", "dht_nodes": 3})
        return httpx.Response(404)

    @property
    def paths(self) -> list[str]:
        return [r.url.path for r in self.requests]


class HeldNet(Net):
    """Rejects every login, holding the first open until a second arrives (or 0.5 s pass): a
    second login sent while the first is unanswered is one a shared lock would have held back."""

    def __init__(self) -> None:
        super().__init__(lambda _: httpx.Response(401))
        self._second = anyio.Event()

    async def __call__(self, request: httpx.Request) -> httpx.Response:  # type: ignore[override]
        self.requests.append(request)
        if request.url.path == LOGIN:
            if self.paths.count(LOGIN) == 1:
                with anyio.move_on_after(0.5):
                    await self._second.wait()
            else:
                self._second.set()
        return httpx.Response(401)


class Stack:
    def __init__(
        self,
        data_dir: Path,
        net: Net,
        env: dict[str, str] | None = None,
        instance: dict[str, Any] | None = None,
    ) -> None:
        self.data_dir = data_dir
        self.env = env or dict(ENV)
        chosen: dict[str, Any] = instance or INSTANCE
        (data_dir / "config.yaml").write_text(
            yaml.safe_dump(json.loads(json.dumps({"instances": [chosen]}))), encoding="utf-8"
        )
        self.db = Database(data_dir / "mcparr.db")
        for source in chosen["credential"].values():
            self.db.confirm_binding(f"env:{source['env']}", URL)
        self.net = net
        self.runtime = self.load(create=True)
        self.service = McpService(
            runtime=self.runtime,
            kinds=KINDS,
            db=self.db,
            health=Health(),
            transport=httpx.MockTransport(net),
        )

    def load(self, *, create: bool = False) -> Runtime:
        return load_runtime(
            self.data_dir,
            kinds={k: v.schema for k, v in KINDS.items()},
            tools=tool_names(KINDS),
            env=self.env,
            create_credentials=create,
        )

    async def call(
        self, tool: str, arguments: dict[str, Any] | None = None
    ) -> types.CallToolResult:
        async with Client(self.service.server, mode="legacy") as c:
            return await c.call_tool(tool, arguments or {})

    def digest(self, credentials: dict[str, str] | None = None) -> str:
        values = credentials or {"username": ENV["QBT_USER"], "password": ENV["QBT_PASS"]}
        return credential_hmac(open_credential_file(self.data_dir, create=False), values)


def text(result: types.CallToolResult) -> str:
    content = result.content[0]
    assert isinstance(content, types.TextContent)
    return content.text


async def test_a_tool_logs_in_with_the_instance_credential(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net())
    result = await stack.call("qbittorrent_transfer")
    assert not result.is_error
    assert stack.net.paths == [LOGIN, "/api/v2/transfer/info"]
    assert httpx.QueryParams(stack.net.requests[0].content.decode()) == httpx.QueryParams(
        {"username": "fake-user", "password": "fake-password-0000"}
    )
    assert stack.net.requests[1].headers["cookie"] == "SID=fake-session-0000"
    assert "fake-password-0000" not in json.dumps(result.structured_content)


async def test_an_api_key_reads_with_a_bearer_token_and_never_logs_in(tmp_path: Path) -> None:
    key = "qbt_fakefakefakefakefakefakefake"
    instance = {**INSTANCE, "credential": {"api_key": {"env": "QBT_KEY"}}}
    stack = Stack(tmp_path, Net(), env={"QBT_KEY": key}, instance=instance)
    assert not (await stack.call("qbittorrent_transfer")).is_error
    assert not (await stack.call("stack_health")).is_error
    assert LOGIN not in stack.net.paths
    assert stack.net.paths == ["/api/v2/transfer/info", "/api/v2/app/version"]
    assert {r.headers["authorization"] for r in stack.net.requests} == {f"Bearer {key}"}


async def test_a_rejected_login_is_stored_and_not_sent_again_by_any_caller(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    first = await stack.call("qbittorrent_transfer")
    assert first.is_error
    assert "login rejected" in text(first)
    assert stack.db.is_login_rejected(stack.digest())
    # Later tool calls, stack_health and another process's service send nothing.
    again = await stack.call("qbittorrent_torrents")
    assert again.is_error
    assert "change the credential" in text(again)
    health = await stack.call("stack_health")
    assert health.structured_content is not None
    [qbt] = health.structured_content["instances"]
    assert qbt["state"] == "error"
    assert "change the credential" in qbt["detail"]
    other = McpService(
        runtime=stack.load(),
        kinds=KINDS,
        db=Database(tmp_path / "mcparr.db"),
        health=Health(),
        transport=httpx.MockTransport(stack.net),
    )
    async with Client(other.server, mode="legacy") as c:
        assert (await c.call_tool("qbittorrent_categories", {})).is_error
    assert stack.net.paths == [LOGIN]
    [entry, *_] = stack.db.recent_activity()
    assert "fake-password-0000" not in json.dumps(entry.__dict__, default=str)


async def test_a_changed_password_logs_in_again(tmp_path: Path) -> None:
    net = Net(lambda _: httpx.Response(200, text="Fails."))
    stack = Stack(tmp_path, net)
    assert (await stack.call("qbittorrent_transfer")).is_error
    net.login = ok
    changed = Stack.__new__(Stack)
    changed.__dict__.update(stack.__dict__)
    changed.env = {**ENV, "QBT_PASS": "fake-password-0001"}
    changed.service = McpService(
        runtime=changed.load(),
        kinds=KINDS,
        db=stack.db,
        health=Health(),
        transport=httpx.MockTransport(net),
    )
    result = await changed.call("qbittorrent_transfer")
    assert not result.is_error
    assert net.paths == [LOGIN, LOGIN, "/api/v2/transfer/info"]


async def test_concurrent_calls_store_a_rejection_before_the_next_login(tmp_path: Path) -> None:
    stack = Stack(tmp_path, HeldNet())
    async with Client(stack.service.server, mode="legacy") as c, anyio.create_task_group() as tg:
        for tool in ("qbittorrent_transfer", "qbittorrent_torrents", "qbittorrent_categories"):
            tg.start_soon(c.call_tool, tool, {})
    assert stack.net.paths == [LOGIN]


async def test_a_banned_address_is_not_stored(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(403)))
    result = await stack.call("qbittorrent_transfer")
    assert result.is_error
    assert "banned" in text(result)
    assert not stack.db.is_login_rejected(stack.digest())


async def test_stack_health_logs_in_and_reads_the_version(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net())
    result = await stack.call("stack_health")
    assert result.structured_content is not None
    [qbt] = result.structured_content["instances"]
    assert (qbt["state"], qbt["version"]) == ("ok", "v5.1.0")
    assert stack.net.paths == [LOGIN, "/api/v2/app/version"]


async def test_the_test_button_uses_and_fills_the_same_store(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    plan = inst.TestPlan(stack.runtime.config.instances[0], QBITTORRENT, {}, ())
    values = {"username": "fake-user", "password": "fake-password-0000"}
    credential_file = open_credential_file(tmp_path, create=False)
    transport = httpx.MockTransport(stack.net)
    first = await inst.run_test(
        plan, values, transport, stack.db, credential_file, stack.service.login_locks
    )
    assert first.state == "error"
    assert "login rejected" in (first.detail or "")
    assert stack.db.is_login_rejected(stack.digest())
    second = await inst.run_test(
        plan, values, transport, stack.db, credential_file, stack.service.login_locks
    )
    assert "change the credential" in (second.detail or "")
    assert (await stack.call("qbittorrent_transfer")).is_error
    assert stack.net.paths == [LOGIN]
    # A new password is tried, once.
    stack.net.login = ok
    third = await inst.run_test(
        plan,
        {**values, "password": "fake-password-0001"},
        transport,
        stack.db,
        credential_file,
        stack.service.login_locks,
    )
    assert (third.state, third.version) == ("ok", "v5.1.0")
    assert stack.net.paths == [LOGIN, LOGIN, "/api/v2/app/version"]


# The first process: a first start of a data directory that names only references, so the
# credential file (and its HMAC secret) is created now. Its one qBittorrent call is rejected.
FIRST_PROCESS = """
import sys
from pathlib import Path

import anyio
import httpx
from mcp import Client

from mcparr.cli import tool_names
from mcparr.credentials import CREDENTIAL_FILE
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.runtime import load_runtime
from mcparr.service import McpService

data_dir = Path(sys.argv[1])
assert not (data_dir / CREDENTIAL_FILE).exists()
kinds = {"qbittorrent": QBITTORRENT}
runtime = load_runtime(
    data_dir,
    kinds={k: v.schema for k, v in kinds.items()},
    tools=tool_names(kinds),
    env={"QBT_USER": "fake-user", "QBT_PASS": "fake-password-0000"},
    create_credentials=True,
)
sent = []


def answer(request):
    sent.append(request.url.path)
    return httpx.Response(401)


service = McpService(
    runtime=runtime,
    kinds=kinds,
    db=Database(data_dir / "mcparr.db"),
    health=Health(),
    transport=httpx.MockTransport(answer),
)


async def main():
    async with Client(service.server, mode="legacy") as c:
        result = await c.call_tool("qbittorrent_transfer", {})
    assert result.is_error, result
    assert sent == ["/api/v2/auth/login"], sent


anyio.run(main)
"""


def test_a_login_rejected_by_one_process_is_not_sent_by_the_next(tmp_path: Path) -> None:
    import subprocess
    import sys

    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps({"instances": [INSTANCE]}))), encoding="utf-8"
    )
    db = Database(tmp_path / "mcparr.db")
    for reference in ("env:QBT_USER", "env:QBT_PASS"):
        db.confirm_binding(reference, URL)
    subprocess.run([sys.executable, "-c", FIRST_PROCESS, str(tmp_path)], check=True, timeout=120)
    secret = (tmp_path / "credentials.json").read_bytes()

    # The next process: a restart keeps the credential file and its secret, and sends nothing.
    net = Net(ok)

    async def second() -> types.CallToolResult:
        runtime = load_runtime(
            tmp_path,
            kinds={k: v.schema for k, v in KINDS.items()},
            tools=tool_names(KINDS),
            env=dict(ENV),
        )
        service = McpService(
            runtime=runtime,
            kinds=KINDS,
            db=Database(tmp_path / "mcparr.db"),
            health=Health(),
            transport=httpx.MockTransport(net),
        )
        async with Client(service.server, mode="legacy") as c:
            return await c.call_tool("qbittorrent_transfer", {})

    result = anyio.run(second)
    assert result.is_error
    assert "change the credential" in text(result)
    assert net.requests == []
    assert (tmp_path / "credentials.json").read_bytes() == secret


async def test_a_test_and_a_tool_call_at_once_log_in_once(tmp_path: Path) -> None:
    stack = Stack(tmp_path, HeldNet())
    plan = inst.TestPlan(stack.runtime.config.instances[0], QBITTORRENT, {}, ())
    values = {"username": "fake-user", "password": "fake-password-0000"}
    credential_file = open_credential_file(tmp_path, create=False)

    async def test_button() -> None:
        await inst.run_test(
            plan,
            values,
            httpx.MockTransport(stack.net),
            stack.db,
            credential_file,
            stack.service.login_locks,
        )

    async def tool_call() -> None:
        await stack.call("qbittorrent_transfer")

    async with anyio.create_task_group() as tg:
        tg.start_soon(tool_call)
        tg.start_soon(test_button)
    assert stack.net.paths == [LOGIN]


def test_the_interface_shares_the_service_login_locks(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net())
    state = web_state(stack.service, stack.db, tmp_path, Health(), KINDS, ENV)
    assert state.login_locks is stack.service.login_locks


# --- through the interface's Test endpoint ------------------------------------------------------

ADMIN_PASSWORD = "fake-admin-password-0000"


@contextlib.asynccontextmanager
async def interface(stack: Stack) -> AsyncIterator[httpx.AsyncClient]:
    """The interface as `mcparr` serves it, sharing the MCP service's state (cli.web_state)."""
    auth.create_admin(stack.db, stack.data_dir, "admin", ADMIN_PASSWORD)
    state = web_state(stack.service, stack.db, stack.data_dir, Health(), KINDS, stack.env)
    state.transport = httpx.MockTransport(stack.net)
    app = HttpApp(stack.service.server, lambda: stack.service.runtime, build_api(state))
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app),
        base_url="http://localhost:9797",
        headers={"origin": "http://localhost:9797"},
    ) as c:
        response = await c.post(
            "/api/v1/login", json={"username": "admin", "password": ADMIN_PASSWORD}
        )
        assert response.status_code == 200
        c.headers["x-csrf-token"] = response.json()["csrf_token"]
        yield c


def draft(password: str | None = None) -> dict[str, Any]:
    """The saved instance as the form sends it, or with a new password typed in."""
    credential: dict[str, Any] = {
        "username": {"source": "env", "env": "QBT_USER"},
        "password": {"source": "env", "env": "QBT_PASS"},
    }
    if password is not None:
        credential["password"] = {"source": "stored", "value": password}
    return {"kind": "qbittorrent", "name": "qbt", "url": URL, "credential": credential}


async def press_test(c: httpx.AsyncClient, password: str | None = None) -> dict[str, Any]:
    response = await c.post(
        "/api/v1/instances/test",
        json={"instance": draft(password), "original": "qbt", "password": ADMIN_PASSWORD},
    )
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


async def test_testing_another_password_does_not_free_the_saved_one(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    assert (await stack.call("qbittorrent_transfer")).is_error  # the saved password, rejected
    async with interface(stack) as c:
        tried = await press_test(c, "fake-password-0002")  # another, tried with Test and rejected
        assert "login rejected" in tried["detail"]
        again = await press_test(c)  # the saved one, from Test
        assert "change the credential" in again["detail"]
    assert "change the credential" in text(await stack.call("qbittorrent_transfer"))
    assert stack.net.paths == [LOGIN, LOGIN]
    sent = [httpx.QueryParams(r.content.decode())["password"] for r in stack.net.requests]
    assert sent == ["fake-password-0000", "fake-password-0002"]


async def retry_login(c: httpx.AsyncClient, password: str | None = None) -> httpx.Response:
    body: dict[str, Any] = {"instance": draft(), "original": "qbt", "retry_login": True}
    if password is not None:
        body["password"] = password
    return await c.post("/api/v1/instances/test", json=body)


async def test_a_retry_the_password_confirms_clears_the_rejection_and_logs_in_once(
    tmp_path: Path,
) -> None:
    # #46: a rejection (here a 401 from a proxy, say) is cleared only by a retry the
    # administrator's password confirms, and that retry sends one login.
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    assert (await stack.call("qbittorrent_transfer")).is_error
    async with interface(stack) as c:
        withheld = await press_test(c)
        assert "change the credential" in withheld["detail"]
        assert withheld["login_withheld"] is True
        # The address is confirmed, but a retry still needs the password, and a wrong one
        # clears nothing.
        unasked = await retry_login(c)
        assert unasked.status_code == 403
        assert unasked.json() == {
            "error": "trying a rejected login again needs your password",
            "password_required": True,
        }
        wrong = await retry_login(c, "fake-wrong-password-0000")
        assert wrong.status_code == 403
        assert stack.db.is_login_rejected(stack.digest())
        assert stack.net.paths == [LOGIN]
        stack.net.login = ok  # the cause is fixed
        retried = await retry_login(c, ADMIN_PASSWORD)
        assert retried.status_code == 200, retried.text
        assert (retried.json()["state"], retried.json()["login_withheld"]) == ("ok", False)
        # Wrong retry passwords count as failed logins: the sixth is refused before any check.
        for _ in range(4):
            assert (await retry_login(c, "fake-wrong-password-0000")).status_code == 403
        assert (await retry_login(c, "fake-wrong-password-0000")).status_code == 429
    assert not stack.db.is_login_rejected(stack.digest())
    assert not (await stack.call("qbittorrent_transfer")).is_error
    assert stack.net.paths == [
        LOGIN,
        LOGIN,
        "/api/v2/app/version",
        LOGIN,
        "/api/v2/transfer/info",
    ]


async def test_a_retry_rejected_again_withholds_the_credential_again(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    assert (await stack.call("qbittorrent_transfer")).is_error
    async with interface(stack) as c:
        retried = await retry_login(c, ADMIN_PASSWORD)
        assert retried.status_code == 200, retried.text
        assert "login rejected" in retried.json()["detail"]
        assert retried.json()["login_withheld"] is True
        again = await press_test(c)
        assert "change the credential" in again["detail"]
        refused = await c.post(
            "/api/v1/instances/test",
            json={"instance": draft(), "original": "qbt", "retry_login": "yes"},
        )
        assert refused.status_code == 400
    assert "change the credential" in text(await stack.call("qbittorrent_transfer"))
    assert stack.net.paths == [LOGIN, LOGIN]


class SlowRejectNet(Net):
    """Rejects every login, a moment after it arrives."""

    def __init__(self) -> None:
        super().__init__(lambda _: httpx.Response(401))

    async def __call__(self, request: httpx.Request) -> httpx.Response:  # type: ignore[override]
        self.requests.append(request)
        await anyio.sleep(0.2)
        return httpx.Response(401)


async def test_two_retries_at_once_send_one_login(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # #46: a double submit sends two retries, each confirmed by the password. The first clears the
    # rejection and is rejected again; the second may clear only rejections stored before its
    # password was checked, so the first one's fresh rejection withholds it.
    stack = Stack(tmp_path, SlowRejectNet())
    assert (await stack.call("qbittorrent_transfer")).is_error
    answers: list[dict[str, Any]] = []
    async with interface(stack) as c:

        async def retry() -> None:
            response = await retry_login(c, ADMIN_PASSWORD)
            assert response.status_code == 200, response.text
            answers.append(response.json())

        with caplog.at_level(logging.INFO, logger="mcparr.logins"):
            async with anyio.create_task_group() as tg:
                tg.start_soon(retry)
                tg.start_soon(retry)
    assert stack.net.paths == [LOGIN, LOGIN]
    assert sorted("login rejected" in a["detail"] for a in answers) == [False, True]
    assert all(a["login_withheld"] for a in answers)
    # Only the retry that cleared a rejection says so.
    assert [r.getMessage() for r in caplog.records if r.name == "mcparr.logins"] == [
        "instance qbt: a rejected login is tried once more"
    ]


async def test_a_retry_whose_claim_fails_sends_no_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    assert (await stack.call("qbittorrent_transfer")).is_error

    def broken(*_: object) -> None:
        raise sqlite3.OperationalError("database is locked")

    monkeypatch.setattr(Database, "claim_login_retry", broken)
    async with interface(stack) as c:
        retried = await retry_login(c, ADMIN_PASSWORD)
    assert retried.status_code == 200, retried.text
    assert retried.json()["state"] == "error"
    assert retried.json()["login_withheld"] is True
    assert stack.net.paths == [LOGIN]


def refused(_: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("connection refused")


def unanswered(_: httpx.Request) -> httpx.Response:
    raise httpx.ReadTimeout("timed out")


def banned(_: httpx.Request) -> httpx.Response:
    return httpx.Response(403)


def bad_gateway(_: httpx.Request) -> httpx.Response:
    return httpx.Response(502)


# A retry's login that ends without success and without a rejection: nothing is stored.
FAILURES: list[Answer] = [banned, bad_gateway, refused, unanswered]
FAILURE_IDS = ["banned", "bad-gateway", "refused", "no-answer"]


@pytest.mark.parametrize("answer", FAILURES, ids=FAILURE_IDS)
async def test_a_retry_that_gets_no_answer_on_the_credential_keeps_it_withheld(
    tmp_path: Path, answer: Answer
) -> None:
    # #46: only a login that succeeds frees the credential. A ban, a proxy error or no connection
    # says nothing about it, so later calls still send no login.
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    assert (await stack.call("qbittorrent_transfer")).is_error
    stack.net.login = answer
    async with interface(stack) as c:
        retried = await retry_login(c, ADMIN_PASSWORD)
        assert retried.status_code == 200, retried.text
        assert retried.json()["state"] != "ok"
        assert retried.json()["login_withheld"] is True
    assert stack.db.is_login_rejected(stack.digest())
    for tool in ("qbittorrent_transfer", "qbittorrent_torrents"):
        assert "change the credential" in text(await stack.call(tool))
    assert stack.net.paths == [LOGIN, LOGIN]


class AsyncNet(Net):
    """Rejects logins with 401 until ``slow_login`` is set, then answers them with it."""

    def __init__(self) -> None:
        super().__init__(lambda _: httpx.Response(401))
        self.slow_login: Callable[[httpx.Request], Awaitable[httpx.Response]] | None = None

    async def __call__(self, request: httpx.Request) -> httpx.Response:  # type: ignore[override]
        if request.url.path == LOGIN and self.slow_login is not None:
            self.requests.append(request)
            return await self.slow_login(request)
        return super().__call__(request)


@pytest.mark.parametrize("answer", FAILURES, ids=FAILURE_IDS)
async def test_two_retries_at_once_send_one_login_after_a_ban_or_error(
    tmp_path: Path, answer: Answer
) -> None:
    # A ban, an error or no answer stores nothing, so the second retry must find the first one's
    # claim, not a gap.
    net = AsyncNet()
    stack = Stack(tmp_path, net)
    assert (await stack.call("qbittorrent_transfer")).is_error

    async def slow(request: httpx.Request) -> httpx.Response:
        await anyio.sleep(0.2)
        return answer(request)

    net.slow_login = slow
    answers: list[dict[str, Any]] = []
    async with interface(stack) as c:

        async def retry() -> None:
            response = await retry_login(c, ADMIN_PASSWORD)
            assert response.status_code == 200, response.text
            answers.append(response.json())

        async with anyio.create_task_group() as tg:
            tg.start_soon(retry)
            tg.start_soon(retry)
    assert net.paths == [LOGIN, LOGIN]
    assert all(a["login_withheld"] for a in answers)
    assert "change the credential" in text(await stack.call("qbittorrent_transfer"))
    assert net.paths == [LOGIN, LOGIN]


async def test_two_retries_at_once_log_in_twice_when_the_first_succeeds(tmp_path: Path) -> None:
    # Pinned as documented (#46): the first retry's login is accepted and clears the rejection, so
    # the second, waiting on the lock, finds nothing to claim and logs in too, with a credential
    # that has just worked. No failed login is added.
    net = AsyncNet()
    stack = Stack(tmp_path, net)
    assert (await stack.call("qbittorrent_transfer")).is_error

    async def accepted(request: httpx.Request) -> httpx.Response:
        await anyio.sleep(0.2)
        return ok(request)

    net.slow_login = accepted
    answers: list[dict[str, Any]] = []
    async with interface(stack) as c:

        async def retry() -> None:
            response = await retry_login(c, ADMIN_PASSWORD)
            assert response.status_code == 200, response.text
            answers.append(response.json())

        async with anyio.create_task_group() as tg:
            tg.start_soon(retry)
            tg.start_soon(retry)
    version = "/api/v2/app/version"
    assert net.paths == [LOGIN, LOGIN, version, LOGIN, version]
    assert [(a["state"], a["login_withheld"]) for a in answers] == [("ok", False), ("ok", False)]
    assert not stack.db.is_login_rejected(stack.digest())


async def test_another_process_sends_no_login_while_a_retry_is_in_flight(tmp_path: Path) -> None:
    # The claimed rejection stays in the shared store for the retry's whole round trip, so a tool
    # call in a second process (its own database handle and locks) is withheld meanwhile. The
    # retry's login then succeeds, and only that frees the credential.
    net = AsyncNet()
    stack = Stack(tmp_path, net)
    assert (await stack.call("qbittorrent_transfer")).is_error
    arrived, release = anyio.Event(), anyio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        arrived.set()
        await release.wait()
        return ok(request)

    net.slow_login = held
    other = McpService(
        runtime=stack.load(),
        kinds=KINDS,
        db=Database(tmp_path / "mcparr.db"),
        health=Health(),
        transport=httpx.MockTransport(net),
    )
    answers: list[dict[str, Any]] = []
    async with interface(stack) as c, anyio.create_task_group() as tg:

        async def retry() -> None:
            response = await retry_login(c, ADMIN_PASSWORD)
            answers.append(response.json())

        tg.start_soon(retry)
        await arrived.wait()
        async with Client(other.server, mode="legacy") as mcp:
            during = await mcp.call_tool("qbittorrent_transfer", {})
        assert "change the credential" in text(during)
        release.set()
    assert net.paths == [LOGIN, LOGIN, "/api/v2/app/version"]
    assert answers[0]["state"] == "ok"
    assert answers[0]["login_withheld"] is False
    assert not stack.db.is_login_rejected(stack.digest())


async def test_another_process_waits_for_a_login_in_flight_and_sends_none_once_rejected(
    tmp_path: Path,
) -> None:
    # #286: a tool call in a second process (its own database handle and locks) starts while the
    # first process's login is unanswered. It waits for that login's outcome rather than send
    # its own, so the rejection stored meanwhile withholds it: one login in all.
    net = AsyncNet()
    stack = Stack(tmp_path, net)
    arrived, release = anyio.Event(), anyio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        if not arrived.is_set():
            arrived.set()
            await release.wait()
        return httpx.Response(401)

    net.slow_login = held
    other = McpService(
        runtime=stack.load(),
        kinds=KINDS,
        db=Database(tmp_path / "mcparr.db"),
        health=Health(),
        transport=httpx.MockTransport(net),
    )
    results: dict[str, types.CallToolResult] = {}

    async def first() -> None:
        results["first"] = await stack.call("qbittorrent_transfer")

    async def second() -> None:
        async with Client(other.server, mode="legacy") as mcp:
            results["second"] = await mcp.call_tool("qbittorrent_transfer", {})

    async with anyio.create_task_group() as tg:
        tg.start_soon(first)
        await arrived.wait()
        tg.start_soon(second)
        await anyio.sleep(0.3)
        assert net.paths == [LOGIN]
        release.set()
    assert net.paths == [LOGIN]
    assert "login rejected" in text(results["first"])
    assert "change the credential" in text(results["second"])


async def test_a_retry_cancelled_after_its_claim_leaves_the_credential_withheld(
    tmp_path: Path,
) -> None:
    net = AsyncNet()
    stack = Stack(tmp_path, net)
    assert (await stack.call("qbittorrent_transfer")).is_error

    async def hung(_: httpx.Request) -> httpx.Response:
        # A cancel waits for a login in flight (#286): this one ends with no answer after it.
        await anyio.sleep(0.6)
        raise httpx.ReadTimeout("timed out")

    net.slow_login = hung
    plan = inst.TestPlan(stack.runtime.config.instances[0], QBITTORRENT, {}, ())
    values = {"username": ENV["QBT_USER"], "password": ENV["QBT_PASS"]}
    with anyio.move_on_after(0.3):
        await inst.run_test(
            plan,
            values,
            httpx.MockTransport(net),
            stack.db,
            open_credential_file(tmp_path, create=False),
            stack.service.login_locks,
            retry_login=stack.db.login_rejection_mark(),
        )
    assert net.paths == [LOGIN, LOGIN]
    assert stack.db.is_login_rejected(stack.digest())
    assert "change the credential" in text(await stack.call("qbittorrent_transfer"))
    assert net.paths == [LOGIN, LOGIN]


async def test_a_retry_accepted_as_its_deadline_fires_still_clears_the_rejection(
    tmp_path: Path,
) -> None:
    # The clear after an accepted login is shielded: a cancel that lands with the answer must not
    # leave a credential the app has just accepted withheld for no reason.
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    assert (await stack.call("qbittorrent_transfer")).is_error
    scope = anyio.CancelScope()

    def accepted_then_cancel(request: httpx.Request) -> httpx.Response:
        scope.cancel()
        return ok(request)

    stack.net.login = accepted_then_cancel
    plan = inst.TestPlan(stack.runtime.config.instances[0], QBITTORRENT, {}, ())
    values = {"username": ENV["QBT_USER"], "password": ENV["QBT_PASS"]}
    with scope:
        await inst.run_test(
            plan,
            values,
            httpx.MockTransport(stack.net),
            stack.db,
            open_credential_file(tmp_path, create=False),
            stack.service.login_locks,
            retry_login=stack.db.login_rejection_mark(),
        )
    assert stack.net.paths.count(LOGIN) == 2
    assert not stack.db.is_login_rejected(stack.digest())


async def test_a_retry_that_succeeds_keeps_a_rejection_stored_after_its_claim(
    tmp_path: Path,
) -> None:
    # Success clears only what the retry claimed: a rejection another process stores while the
    # retry's login is in flight (under another instance's name, say) still withholds it.
    net = AsyncNet()
    stack = Stack(tmp_path, net)
    assert (await stack.call("qbittorrent_transfer")).is_error
    arrived, release = anyio.Event(), anyio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        arrived.set()
        await release.wait()
        return ok(request)

    net.slow_login = held
    answers: list[dict[str, Any]] = []
    async with interface(stack) as c, anyio.create_task_group() as tg:

        async def retry() -> None:
            answers.append((await retry_login(c, ADMIN_PASSWORD)).json())

        tg.start_soon(retry)
        await arrived.wait()
        Database(tmp_path / "mcparr.db").record_login_rejection("qbt-other", stack.digest())
        release.set()
    assert answers[0]["state"] == "ok"
    assert answers[0]["login_withheld"] is True
    assert stack.db.is_login_rejected(stack.digest())


async def overlapping_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Answer
) -> tuple[Stack, list[dict[str, Any]]]:
    """A retry whose password is checked while another retry's login is still unanswered. That
    first login is answered with ``answer`` once the second has taken its mark; any later login
    gets ``answer`` at once."""
    net = AsyncNet()
    stack = Stack(tmp_path, net)
    assert (await stack.call("qbittorrent_transfer")).is_error
    arrived, release, marked = anyio.Event(), anyio.Event(), anyio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        if not arrived.is_set():
            arrived.set()
            await release.wait()
        return answer(request)

    net.slow_login = held
    answers: list[dict[str, Any]] = []
    async with interface(stack) as c, anyio.create_task_group() as tg:

        async def retry() -> None:
            response = await retry_login(c, ADMIN_PASSWORD)
            assert response.status_code == 200, response.text
            answers.append(response.json())

        tg.start_soon(retry)
        await arrived.wait()
        mark = stack.db.login_rejection_mark

        def marking() -> int:
            marked.set()
            return mark()

        monkeypatch.setattr(stack.db, "login_rejection_mark", marking)
        tg.start_soon(retry)
        await marked.wait()
        release.set()
    return stack, answers


async def test_a_retry_sent_while_another_is_unanswered_is_withheld_if_that_is_rejected(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The rejection is stored with a seq above the second retry's mark, so it withholds it.
    stack, answers = await overlapping_retries(tmp_path, monkeypatch, lambda _: httpx.Response(401))
    assert stack.net.paths == [LOGIN, LOGIN]
    assert [a["login_withheld"] for a in answers] == [True, True]
    assert stack.db.is_login_rejected(stack.digest())


@pytest.mark.parametrize("answer", FAILURES, ids=FAILURE_IDS)
async def test_a_retry_sent_while_another_is_unanswered_sends_its_own_login(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, answer: Answer
) -> None:
    # Pinned as documented (#46): the second retry took its mark after the first one's claim.
    # When that login ends with a ban, an error or no answer, nothing newer is stored, so the
    # second claims the same rejection and sends its own login: three in all. Each retry is one
    # login, and the credential stays withheld after both.
    stack, answers = await overlapping_retries(tmp_path, monkeypatch, answer)
    assert stack.net.paths == [LOGIN, LOGIN, LOGIN]
    assert [a["login_withheld"] for a in answers] == [True, True]
    assert stack.db.is_login_rejected(stack.digest())


async def test_a_retry_sent_while_another_is_unanswered_logs_in_too_if_that_succeeds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The first login clears the rejection, so the second has nothing to claim and logs in with
    # the credential that has just worked.
    stack, answers = await overlapping_retries(tmp_path, monkeypatch, ok)
    version = "/api/v2/app/version"
    assert stack.net.paths == [LOGIN, LOGIN, version, LOGIN, version]
    assert [(a["state"], a["login_withheld"]) for a in answers] == [("ok", False), ("ok", False)]
    assert not stack.db.is_login_rejected(stack.digest())


async def test_the_test_endpoint_and_a_tool_call_at_once_log_in_once(tmp_path: Path) -> None:
    stack = Stack(tmp_path, HeldNet())
    async with interface(stack) as c:

        async def tool_call() -> None:
            await stack.call("qbittorrent_transfer")

        async def test_button() -> None:
            await press_test(c)

        for _ in range(3):
            async with anyio.create_task_group() as tg:
                tg.start_soon(test_button)
                tg.start_soon(tool_call)
    assert stack.net.paths == [LOGIN]


async def test_a_renamed_instance_does_not_try_a_rejected_login_again(tmp_path: Path) -> None:
    # R1 across a rename (#166): the same app, address and credential under a new name.
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    assert (await stack.call("qbittorrent_transfer")).is_error
    renamed = {**INSTANCE, "name": "qbt-renamed"}
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps({"instances": [renamed]}))), encoding="utf-8"
    )
    service = McpService(
        runtime=stack.load(),
        kinds=KINDS,
        db=Database(tmp_path / "mcparr.db"),
        health=Health(),
        transport=httpx.MockTransport(stack.net),
    )
    async with Client(service.server, mode="legacy") as c:
        result = await c.call_tool("qbittorrent_transfer", {"instance": "qbt-renamed"})
    assert result.is_error
    assert "change the credential" in text(result)
    assert stack.net.paths == [LOGIN]


async def test_a_rejection_under_another_name_and_address_blocks_the_credential(
    tmp_path: Path,
) -> None:
    # A rejection is found by the credential alone: one recorded by another instance, at another
    # address (or by MCParr 0.2.4 under a name since changed), blocks this login too.
    stack = Stack(tmp_path, Net())
    values = {"username": ENV["QBT_USER"], "password": ENV["QBT_PASS"]}
    digest = credential_hmac(open_credential_file(tmp_path, create=False), values)
    stack.db.record_login_rejection("a-name-since-changed", digest)
    result = await stack.call("qbittorrent_transfer")
    assert result.is_error
    assert "rejected, by this or another instance; change the credential" in text(result)
    assert LOGIN not in stack.net.paths


async def test_two_instances_with_one_credential_send_one_login_at_once(tmp_path: Path) -> None:
    # Logins with one credential share one lock (#173): two instances, under different names and
    # addresses, each call at once against a rejecting app, and only one login is ever sent.
    other_url = "http://198.51.100.20:8080"
    other = {**INSTANCE, "name": "qbt-two", "url": other_url}
    stack = Stack(tmp_path, HeldNet())
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps({"instances": [INSTANCE, other]}))),
        encoding="utf-8",
    )
    for reference in ("env:QBT_USER", "env:QBT_PASS"):
        stack.db.confirm_binding(reference, other_url)
    service = McpService(
        runtime=stack.load(),
        kinds=KINDS,
        db=stack.db,
        health=Health(),
        transport=httpx.MockTransport(stack.net),
    )
    async with Client(service.server, mode="legacy") as c, anyio.create_task_group() as tg:
        for name in ("qbt", "qbt-two"):
            tg.start_soon(c.call_tool, "qbittorrent_transfer", {"instance": name})
    assert stack.net.paths == [LOGIN]


@contextlib.contextmanager
def own_log(stack: Stack) -> Iterator[io.StringIO]:
    """MCParr's log for ``stack``'s database and a console stream, its handlers removed after."""
    stream = io.StringIO()
    configure_logging(stack.db, process="server", level="info", stdio=False, stream=stream)
    try:
        yield stream
    finally:
        for logger in (logging.getLogger("mcparr"), logging.getLogger()):
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


async def test_mcparrs_own_log_removes_held_values_outside_a_tool_call(tmp_path: Path) -> None:
    # #134: a value an app writes back can reach MCParr's log through an error's text, outside
    # any tool call; the log is shown in the interface and can be sent off the host.
    stack = Stack(tmp_path, Net())
    with own_log(stack) as stream:
        logging.getLogger("mcparr.test").warning("the app said: no user for %s", ENV["QBT_PASS"])
        assert ENV["QBT_PASS"] not in stack.db.logs_after()[-1].message
        # Another library's record, which goes to the console only.
        logging.getLogger("uvicorn.error").warning("bad request: %s", ENV["QBT_PASS"])
        assert "bad request: [REDACTED]" in stream.getvalue()
        assert ENV["QBT_PASS"] not in stream.getvalue()
        # A reload holds the new values from then on.
        stack.env = {**ENV, "QBT_PASS": "fake-password-0001"}
        stack.service.use(stack.load())
        logging.getLogger("mcparr.test").warning(
            "the app said: no user for %s", "fake-password-0001"
        )
        assert "fake-password-0001" not in stack.db.logs_after()[-1].message


@pytest.mark.parametrize("serve", ["serve_http", "serve_stdio"])
async def test_mcparrs_own_log_holds_values_from_its_first_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, serve: str
) -> None:
    # #134: a line the server writes before its MCP service exists has held values removed too.
    stack = Stack(tmp_path, Net())
    hold_for_process(HeldSecrets(()))  # as a fresh process starts

    class Started(Exception):
        pass

    def first_line(**_: object) -> None:
        logging.getLogger("mcparr.test").warning("early: %s", ENV["QBT_PASS"])
        raise Started

    monkeypatch.setattr(cli, "McpService", first_line)
    try:
        with pytest.raises(Started):
            await getattr(cli, serve)(tmp_path, kinds=KINDS, env=ENV)
        assert "early: [REDACTED]" in stack.db.logs_after()[-1].message
    finally:
        for logger in (logging.getLogger("mcparr"), logging.getLogger()):
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


async def test_an_interface_test_holds_the_values_it_sends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #134: a password typed into the form and tested before it is saved is not held yet; a line
    # the Test writes (an app's error, a traceback) has it removed all the same.
    stack = Stack(tmp_path, Net())
    run_test = inst.run_test

    async def logging_run_test(plan: Any, values: Any, *args: Any, **kwargs: Any) -> Any:
        logging.getLogger("mcparr.test").warning("the app said: %s", values["password"])
        result = await run_test(plan, values, *args, **kwargs)
        # A detail that carries the value, as the Test's own line shows it.
        return dataclasses.replace(result, detail=f"rejected {values['password']}")

    monkeypatch.setattr(inst, "run_test", logging_run_test)
    with own_log(stack) as stream:
        async with interface(stack) as c:
            await press_test(c, "fake-password-0003")
        assert "fake-password-0003" not in stream.getvalue()
        assert "the app said: [REDACTED]" in stream.getvalue()
        assert "(rejected [REDACTED])" in stream.getvalue()


class EchoNet(Net):
    """Lists one torrent whose name is ``echo``: an app that wrote a value it was sent back."""

    def __init__(self, echo: str) -> None:
        super().__init__()
        self.echo = echo

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v2/torrents/info":
            self.requests.append(request)
            return httpx.Response(200, json=[{"name": f"login failed for {self.echo}"}])
        return super().__call__(request)


async def torrent_names(stack: Stack) -> str:
    result = await stack.call("qbittorrent_torrents", {"filter": "downloading"})
    assert not result.is_error, text(result)
    return json.dumps(result.structured_content)


async def test_a_value_an_interface_test_sent_stays_held_after_the_test(tmp_path: Path) -> None:
    # #281: an app can write a password that Test sent, never saved, into what a later tool call
    # reads; the value stays held in this process, in answers and in MCParr's own log.
    stack = Stack(tmp_path, EchoNet("fake-password-0004"))
    async with interface(stack) as c:
        await press_test(c, "fake-password-0004")
    with own_log(stack) as stream:
        logging.getLogger("mcparr.test").warning("the app said: %s", "fake-password-0004")
        assert "the app said: [REDACTED]" in stream.getvalue()
    names = await torrent_names(stack)
    assert "fake-password-0004" not in names
    assert "login failed for [REDACTED]" in names


async def test_a_reload_keeps_a_value_a_test_sent_until_old_values_are_not_held(
    tmp_path: Path,
) -> None:
    # #281: the value is held by this process, not by the configuration it loaded, so a reload
    # keeps it; one that turns old values off drops it, as it drops every changed value.
    stack = Stack(tmp_path, EchoNet("fake-password-0005"))
    async with interface(stack) as c:
        await press_test(c, "fake-password-0005")
    stack.service.use(stack.load())
    assert "fake-password-0005" not in await torrent_names(stack)
    config = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    config["server"] = {"changed_credentials_held_days": 0}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    stack.service.use(stack.load())
    assert "fake-password-0005" in await torrent_names(stack)


async def test_a_test_of_the_saved_values_holds_nothing_more(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net())
    async with interface(stack) as c:
        await press_test(c)
    assert stack.service.unsaved.held(now=time.time()) == {}
    assert stack.service.unsaved.revision == 0


async def test_a_value_a_test_used_is_no_longer_held_once_its_time_ends(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #281: it ends as a changed value's hold does, without waiting for a reload or a Test.
    stack = Stack(tmp_path, EchoNet("fake-password-0006"))
    async with interface(stack) as c:
        await press_test(c, "fake-password-0006")
    assert "fake-password-0006" not in await torrent_names(stack)
    later = time.time() + 30 * 86_400 + 60
    monkeypatch.setattr(time, "time", lambda: later)
    assert "fake-password-0006" in await torrent_names(stack)
    # MCParr's own log stops removing it from that tool call on.
    with own_log(stack) as stream:
        logging.getLogger("mcparr.test").warning("the app said: %s", "fake-password-0006")
        assert "the app said: fake-password-0006" in stream.getvalue()


async def test_a_test_of_an_old_value_holds_it_from_the_test_on(tmp_path: Path) -> None:
    # #281: a value held only as the old value of a changed credential is held for the days
    # from this Test, as an unsaved one is, and not only until its old hold ends.
    stack = Stack(tmp_path, Net())
    stack.env = {**ENV, "QBT_PASS": "fake-password-0007"}
    stack.service.use(carry_changed(stack.runtime, stack.load()))
    assert "fake-password-0000" in stack.service.runtime.held_values()
    async with interface(stack) as c:
        await press_test(c, "fake-password-0000")
    assert "fake-password-0000" in stack.service.unsaved.held(now=time.time())["qbt"]
