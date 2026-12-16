"""A kind that logs in, end to end: tools, stack_health and the Test button share one store (R1)."""

from __future__ import annotations

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr.cli import tool_names
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.logins import credential_hmac
from mcparr.runtime import Runtime, load_runtime
from mcparr.service import McpService
from mcparr.web import instances as inst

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


class Stack:
    def __init__(self, data_dir: Path, net: Net, env: dict[str, str] | None = None) -> None:
        self.data_dir = data_dir
        self.env = env or dict(ENV)
        (data_dir / "config.yaml").write_text(
            yaml.safe_dump(json.loads(json.dumps({"instances": [INSTANCE]}))), encoding="utf-8"
        )
        self.db = Database(data_dir / "mcparr.db")
        for reference in ("env:QBT_USER", "env:QBT_PASS"):
            self.db.confirm_binding(reference, URL)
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


async def test_a_rejected_login_is_stored_and_not_sent_again_by_any_caller(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    first = await stack.call("qbittorrent_transfer")
    assert first.is_error
    assert "login rejected" in text(first)
    assert stack.db.is_login_rejected("qbt", stack.digest())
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
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
    async with Client(stack.service.server, mode="legacy") as c, anyio.create_task_group() as tg:
        for tool in ("qbittorrent_transfer", "qbittorrent_torrents", "qbittorrent_categories"):
            tg.start_soon(c.call_tool, tool, {})
    assert stack.net.paths == [LOGIN]


async def test_a_banned_address_is_not_stored(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(403)))
    result = await stack.call("qbittorrent_transfer")
    assert result.is_error
    assert "banned" in text(result)
    assert not stack.db.is_login_rejected("qbt", stack.digest())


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
    assert stack.db.is_login_rejected("qbt", stack.digest())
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
    stack = Stack(tmp_path, Net(lambda _: httpx.Response(401)))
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
    from mcparr.cli import web_state

    stack = Stack(tmp_path, Net())
    state = web_state(stack.service, stack.db, tmp_path, Health(), KINDS, ENV)
    assert state.login_locks is stack.service.login_locks
