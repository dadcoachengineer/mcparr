"""Threadfin's API sign-in, end to end: a rejected one is retried from Test, and only from Test."""

from __future__ import annotations

import contextlib
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr.cli import tool_names, web_state
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds.threadfin import THREADFIN
from mcparr.logins import credential_hmac
from mcparr.runtime import load_runtime
from mcparr.service import McpService
from mcparr.web import auth
from mcparr.web.api import build_api

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.30:34400"
ENV = {"TF_USER": "fake-user", "TF_PASS": "fake-password-0000"}
KINDS = {"threadfin": THREADFIN}
TOKEN = "fake-token-0000-AbCdEfGh"
ADMIN_PASSWORD = "fake-admin-password-0000"
WRONG = {"status": False, "err": "User authentication failed"}
GOOD = {"status": True, "token": TOKEN}
STATUS = {
    "status": True,
    "epg.source": "PMS",
    "streams.active": 12,
    "streams.all": 40,
    "version.threadfin": "1.2.40",
}


class Threadfin:
    """A Threadfin whose answer to the login can be changed, and that records every command."""

    def __init__(self) -> None:
        self.login: dict[str, Any] = WRONG
        self.commands: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.url.path == "/discover.json":
            return httpx.Response(
                200, json={"DeviceAuth": "threadfin", "FirmwareVersion": "1.2.40"}
            )
        if request.url.path == "/lineup_status.json":
            return httpx.Response(200, json={"ScanInProgress": 0})
        command = json.loads(request.content)["cmd"]
        self.commands.append(command)
        return httpx.Response(200, json=self.login if command == "login" else STATUS)


class Stack:
    def __init__(self, data_dir: Path, net: Threadfin) -> None:
        self.data_dir, self.net = data_dir, net
        credential = {"username": {"env": "TF_USER"}, "password": {"env": "TF_PASS"}}
        instance = {"kind": "threadfin", "name": "tf", "url": URL, "credential": credential}
        (data_dir / "config.yaml").write_text(
            yaml.safe_dump({"instances": [instance]}), encoding="utf-8"
        )
        self.db = Database(data_dir / "mcparr.db")
        for source in credential.values():
            self.db.confirm_binding(f"env:{source['env']}", URL)
        runtime = load_runtime(
            data_dir,
            kinds={k: v.schema for k, v in KINDS.items()},
            tools=tool_names(KINDS),
            env=ENV,
            create_credentials=True,
        )
        self.service = McpService(
            runtime=runtime,
            kinds=KINDS,
            db=self.db,
            health=Health(),
            transport=httpx.MockTransport(net),
        )

    async def status(self) -> dict[str, Any]:
        async with Client(self.service.server, mode="legacy") as c:
            result: types.CallToolResult = await c.call_tool("threadfin_status", {})
        assert not result.is_error
        assert result.structured_content is not None
        return dict(result.structured_content)

    def rejected(self) -> bool:
        digest = credential_hmac(
            open_credential_file(self.data_dir, create=False),
            {"username": ENV["TF_USER"], "password": ENV["TF_PASS"]},
        )
        return self.db.is_login_rejected(digest)


@contextlib.asynccontextmanager
async def interface(stack: Stack) -> AsyncIterator[httpx.AsyncClient]:
    auth.create_admin(stack.db, stack.data_dir, "admin", ADMIN_PASSWORD)
    state = web_state(stack.service, stack.db, stack.data_dir, Health(), KINDS, ENV)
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


async def press_test(c: httpx.AsyncClient, *, retry: bool = False) -> dict[str, Any]:
    instance = {
        "kind": "threadfin",
        "name": "tf",
        "url": URL,
        "credential": {
            "username": {"source": "env", "env": "TF_USER"},
            "password": {"source": "env", "env": "TF_PASS"},
        },
    }
    body: dict[str, Any] = {"instance": instance, "original": "tf"}
    if retry:
        body["retry_login"] = True
    response = await c.post("/api/v1/instances/test", json=body)
    assert response.status_code == 200, response.text
    result: dict[str, Any] = response.json()
    return result


async def test_a_retry_from_test_signs_in_once_and_frees_a_rejected_login(tmp_path: Path) -> None:
    net = Threadfin()
    stack = Stack(tmp_path, net)
    async with interface(stack) as c:
        # Test itself signs in, is refused, and says why. It offers the retry.
        first = await press_test(c)
        assert first["state"] == "error"
        assert "refused the instance's user name or password" in first["detail"]
        assert first["login_withheld"] is True
        assert stack.rejected()
        assert net.commands == ["login"]
        # A plain Test, pressed again, and a tool call send no second login.
        for _ in range(3):
            again = await press_test(c)
            assert again["login_withheld"] is True
        assert (await stack.status())["api"] == "sign_in_rejected"
        assert net.commands == ["login"]
        # The cause is mended. Test without a retry still sends nothing.
        net.login = GOOD
        assert (await press_test(c))["state"] == "error"
        assert net.commands == ["login"]
        # The retry signs in once, says ok and frees the credential.
        retried = await press_test(c, retry=True)
        assert (retried["state"], retried["login_withheld"]) == ("ok", False)
        assert net.commands == ["login", "login", "status"]
    assert not stack.rejected()
    read = await stack.status()
    assert (read["api"], read["playlist_streams"]) == ("read", 40)
    assert net.commands == ["login", "login", "status", "login", "status"]


async def test_a_retry_that_is_refused_again_withholds_the_login_again(tmp_path: Path) -> None:
    net = Threadfin()
    stack = Stack(tmp_path, net)
    async with interface(stack) as c:
        await press_test(c)
        retried = await press_test(c, retry=True)
        assert (retried["state"], retried["login_withheld"]) == ("error", True)
        assert net.commands == ["login", "login"]
        assert (await press_test(c))["login_withheld"] is True
        assert net.commands == ["login", "login"]
    assert stack.rejected()


async def test_a_good_test_ends_the_pause_that_a_failed_sign_in_left(tmp_path: Path) -> None:
    net = Threadfin()
    accepted, net.login = {"status": True}, {"status": False, "err": "not ready"}
    stack = Stack(tmp_path, net)
    assert (await stack.status())["api"] == "sign_in_unexpected"
    net.login = accepted
    # Threadfin works again, but no sign-in is sent for a minute, and each text says that it may
    # be the last one that failed.
    async with Client(stack.service.server, mode="legacy") as client:
        health: types.CallToolResult = await client.call_tool("stack_health", {})
    assert "none is sent for a minute" in json.dumps(health.structured_content)
    assert (await stack.status())["api"] == "sign_in_unexpected"
    assert net.commands == ["login"]
    async with interface(stack) as c:
        await press_test(c)
    assert (await stack.status())["api"] == "read"
    assert net.commands == ["login", "login", "status", "login", "status"]


async def test_a_login_refused_in_the_pause_is_reported_as_refused(tmp_path: Path) -> None:
    net = Threadfin()
    net.login = {"status": False, "err": "not ready"}
    stack = Stack(tmp_path, net)
    assert (await stack.status())["api"] == "sign_in_unexpected"
    net.login = {"status": False, "err": "User authentication failed"}
    async with interface(stack) as c:
        await press_test(c)
    assert stack.rejected()
    assert (await stack.status())["api"] == "sign_in_rejected"
    assert net.commands == ["login", "login"]
