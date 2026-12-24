"""Deluge end to end through the MCP service: one session for every call, one renewal when Deluge
drops it, a wrong password stored and never sent again, and the session cookie masked (R1, R4)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
import yaml
from deluge_server import PASSWORD, Deluge, session_cookie, torrent
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.deluge import DELUGE
from mcparr.runtime import load_runtime
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.20:8112"
KINDS = {"deluge": DELUGE}
INSTANCE = {
    "kind": "deluge",
    "name": "dl",
    "url": URL,
    "credential": {"password": {"env": "DELUGE_PASS"}},
}


class Stack:
    def __init__(self, data_dir: Path, server: Any, password: str = PASSWORD) -> None:
        (data_dir / "config.yaml").write_text(
            yaml.safe_dump(json.loads(json.dumps({"instances": [INSTANCE]}))), encoding="utf-8"
        )
        self.db = Database(data_dir / "mcparr.db")
        self.db.confirm_binding("env:DELUGE_PASS", URL)
        runtime = load_runtime(
            data_dir,
            kinds={k: v.schema for k, v in KINDS.items()},
            tools=tool_names(KINDS),
            env={"DELUGE_PASS": password},
            create_credentials=True,
        )
        self.server = server
        self.service = McpService(
            runtime=runtime,
            kinds=KINDS,
            db=self.db,
            health=Health(),
            transport=httpx.MockTransport(server),
        )

    async def call(
        self, tool: str, arguments: dict[str, Any] | None = None
    ) -> types.CallToolResult:
        async with Client(self.service.server, mode="legacy") as c:
            return await c.call_tool(tool, arguments or {})


def said(result: types.CallToolResult) -> str:
    return "\n".join(c.text for c in result.content if isinstance(c, types.TextContent))


async def test_every_call_after_the_first_reuses_the_session(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Deluge({"a" * 40: torrent("Show")}))
    for tool in ("deluge_transfer", "deluge_torrents", "deluge_categories", "deluge_torrents"):
        assert not (await stack.call(tool)).is_error, tool
    assert stack.server.logins == 1
    assert stack.server.methods.count("auth.login") == 1


async def test_a_session_deluge_dropped_is_renewed_inside_the_call(tmp_path: Path) -> None:
    stack = Stack(tmp_path, Deluge({"a" * 40: torrent("Show")}))
    await stack.call("deluge_transfer")
    stack.server.forget()
    result = await stack.call("deluge_torrents")
    assert not result.is_error
    assert "Show" in said(result)
    assert stack.server.logins == 2


async def test_a_wrong_password_is_stored_and_no_later_call_sends_a_login(tmp_path: Path) -> None:
    server = Deluge()
    server.password = "another-password-0000"
    stack = Stack(tmp_path, server)
    first = await stack.call("deluge_transfer")
    assert first.is_error
    assert server.methods == ["auth.login"]
    for tool in ("deluge_transfer", "deluge_torrents", "stack_health"):
        await stack.call(tool)
    assert server.methods == ["auth.login"]
    assert PASSWORD not in said(first)


async def test_the_session_cookie_and_the_password_are_masked_wherever_they_come_back(
    tmp_path: Path,
) -> None:
    sid = session_cookie(1)
    server = Deluge({"a" * 40: torrent(f"Show _session_id={sid} and {sid} and {PASSWORD}")})
    stack = Stack(tmp_path, server)
    result = await stack.call("deluge_torrents")
    assert not result.is_error
    out = said(result)
    assert sid not in out
    assert PASSWORD not in out
    assert "Show" in out


async def test_a_web_ui_with_no_daemon_is_an_error_in_plain_words_and_stack_health_says_it(
    tmp_path: Path,
) -> None:
    server = Deluge()
    server.connected = False
    stack = Stack(tmp_path, server)
    result = await stack.call("deluge_torrents")
    assert result.is_error
    assert "no daemon connected" in said(result)
    health = await stack.call("stack_health")
    assert "no daemon connected" in said(health)
    assert not any(m.startswith(("core.", "label.")) for m in server.methods)


async def word_of(tmp_path: Path, handler: Any, tool: str) -> tuple[str, str]:
    """The outcome and the word Activity records for one call of ``tool``."""
    stack = Stack(tmp_path, handler)
    result = await stack.call(tool)
    assert result.is_error
    [entry] = stack.db.recent_activity()
    assert entry.reason is not None
    return entry.outcome, entry.reason


async def test_activity_says_app_error_for_a_web_ui_with_no_daemon(tmp_path: Path) -> None:
    server = Deluge()
    server.connected = False
    assert await word_of(tmp_path, server, "deluge_torrents") == ("error", "app error")


async def test_activity_says_app_error_for_an_error_deluge_answers(tmp_path: Path) -> None:
    server = Deluge()
    server.failing["core.get_session_status"] = {"message": "x", "code": 4}
    assert await word_of(tmp_path, server, "deluge_transfer") == ("error", "app error")


async def test_activity_says_timed_out_for_a_daemon_that_goes_away_after_connected(
    tmp_path: Path,
) -> None:
    server = Deluge()

    def handle(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "core.get_session_status":
            raise httpx.ReadTimeout("hung")
        return server(request)

    assert await word_of(tmp_path, handle, "deluge_transfer") == ("error", "timed out")
    assert server.methods == ["auth.login", "web.connected"]


async def test_activity_says_refused_for_a_wrong_password(tmp_path: Path) -> None:
    server = Deluge()
    server.password = "another-password-0000"
    assert await word_of(tmp_path, server, "deluge_transfer") == ("error", "refused")


async def test_activity_says_refused_for_a_session_refused_right_after_a_login(
    tmp_path: Path,
) -> None:
    server = Deluge()

    def handle(request: httpx.Request) -> httpx.Response:
        response = server(request)
        server.forget()
        return response

    assert await word_of(tmp_path, handle, "deluge_transfer") == ("error", "refused")


async def test_activity_says_unexpected_answer_for_an_answer_of_the_wrong_shape(
    tmp_path: Path,
) -> None:
    server = Deluge()

    def handle(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "core.get_session_status":
            return httpx.Response(200, json={"id": 5, "result": [1], "error": None})
        return server(request)

    assert await word_of(tmp_path, handle, "deluge_transfer") == ("error", "unexpected answer")


async def test_activity_says_too_large_for_an_answer_over_the_limit(tmp_path: Path) -> None:
    server = Deluge()

    def handle(request: httpx.Request) -> httpx.Response:
        if json.loads(request.content)["method"] == "core.get_session_status":
            return httpx.Response(200, content=b"x" * (DELUGE.max_response_bytes + 1))
        return server(request)

    assert await word_of(tmp_path, handle, "deluge_transfer") == ("error", "too large")
