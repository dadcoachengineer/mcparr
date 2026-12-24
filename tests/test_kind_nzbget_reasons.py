"""The word Activity records for NZBGet's main failures (#421), through the real server and the
real NZBGet kind over a fake network. Each failure is one MCParr raises itself or one of the
client's, and the word never comes from what NZBGet said."""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import mcp_types as types
import pytest
import yaml
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.nzbget import NZBGET
from mcparr.outbound.client import MAX_STREAMED_BYTES
from mcparr.runtime import load_runtime
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.31:6789"
USER, PASSWORD = "restricted-user", "restricted-pw-4321"
KINDS = {"nzbget": NZBGET}
Handler = Callable[[httpx.Request], httpx.Response]

FIELDS = {"username": {"env": "NZB_USER"}, "password": {"env": "NZB_PASS"}}


def serve(tmp_path: Path, handler: Handler) -> McpService:
    config = {"instances": [{"kind": "nzbget", "name": "usenet", "url": URL, "credential": FIELDS}]}
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    env = {"NZB_USER": USER, "NZB_PASS": PASSWORD}
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env=env,
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    for name in env:
        db.confirm_binding(f"env:{name}", URL)
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )


async def call(
    service: McpService, name: str, arguments: dict[str, object]
) -> types.CallToolResult:
    async with Client(
        service.server, mode="legacy", client_info=types.Implementation(name="t", version="1")
    ) as client:
        return await client.call_tool(name, arguments)


def says(body: object, status: int = 200) -> Handler:
    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    return lambda request: httpx.Response(status, content=data)


def failing(error: Exception) -> Handler:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    return handler


ERROR_ANSWER = {"version": "1.1", "error": {"name": "JSONRPCError", "code": 1, "message": "x"}}
BAD_LOGIN_ANSWER = {
    "version": "1.1",
    "error": {"name": "JSONRPCError", "code": 401, "message": "x"},
}
BIG = b'{"version":"1.1","result":[' + b'"' + b"x" * (NZBGET.max_response_bytes + 1) + b'"]}'


COMMON = [
    pytest.param(says(b"Unauthorized", 401), "refused", id="wrong password"),
    pytest.param(failing(httpx.ConnectError("down")), "unreachable", id="server down"),
    pytest.param(failing(httpx.ReadTimeout("slow")), "timed out", id="timed out"),
    pytest.param(says(b"<html><body>Bad gateway</body></html>"), "unexpected answer", id="html"),
    pytest.param(says({"version": "1.1"}), "unexpected answer", id="no result"),
    pytest.param(says({"version": "1.1", "result": "text"}), "unexpected answer", id="not a list"),
    pytest.param(says(b"oops", 500), "app error", id="http 500"),
]


@pytest.mark.parametrize("tool", ["nzbget_queue", "nzbget_history", "nzbget_transfer"])
@pytest.mark.parametrize(("handler", "reason"), COMMON)
async def test_a_failed_read_records_the_word_of_its_cause(
    tmp_path: Path, tool: str, handler: Handler, reason: str
) -> None:
    service = serve(tmp_path, handler)
    result = await call(service, tool, {"instance": "usenet"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", reason)


@pytest.mark.parametrize(
    ("handler", "reason"),
    [
        pytest.param(says(ERROR_ANSWER), "app error", id="error answer"),
        pytest.param(says(BAD_LOGIN_ANSWER), "refused", id="error answer 401"),
        pytest.param(says(b"x" * (NZBGET.max_response_bytes + 1)), "too large", id="over the cap"),
    ],
)
async def test_a_status_read_records_the_word_of_an_error_answer_and_of_the_cap(
    tmp_path: Path, handler: Handler, reason: str
) -> None:
    service = serve(tmp_path, handler)
    result = await call(service, "nzbget_transfer", {"instance": "usenet"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", reason)


@pytest.mark.parametrize("tool", ["nzbget_queue", "nzbget_history", "nzbget_transfer"])
@pytest.mark.parametrize(
    ("answer", "reason"), [(ERROR_ANSWER, "app error"), (BAD_LOGIN_ANSWER, "refused")]
)
async def test_an_error_answer_in_place_of_a_streamed_result_keeps_nzbgets_own_class(
    tmp_path: Path, tool: str, answer: object, reason: str
) -> None:
    """The ``error`` member is small and is read though the stream skips the rest; the call fails
    clearly and never as an empty list."""
    handler = says(answer) if tool != "nzbget_transfer" else routed(answer)
    service = serve(tmp_path, handler)
    result = await call(service, tool, {"instance": "usenet"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert entry.reason == reason


def routed(answer: object) -> Handler:
    """``status`` and ``servervolumes`` answer, and the queue read has an error in its place."""

    def handler(request: httpx.Request) -> httpx.Response:
        method = json.loads(request.content)["method"]
        if method == "listgroups":
            return httpx.Response(200, content=json.dumps(answer).encode())
        return httpx.Response(200, content=json.dumps({"version": "1.1", "result": {}}).encode())

    return handler


async def test_a_history_over_the_streaming_cap_is_too_large(tmp_path: Path) -> None:
    cap = MAX_STREAMED_BYTES
    entries = b'{"ID":1,"Name":"' + b"x" * 60_000 + b'"},'
    count = cap // len(entries) + 2

    class Endless(httpx.AsyncByteStream):
        async def __aiter__(self) -> AsyncIterator[bytes]:
            yield b'{"version":"1.1","result":['
            for _ in range(count):
                yield entries
            yield b'{"ID":2}]}'

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, stream=Endless())

    service = serve(tmp_path, handler)
    result = await call(service, "nzbget_history", {"instance": "usenet"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert entry.reason == "too large"


async def test_an_instance_that_is_not_there_is_an_unknown_instance(tmp_path: Path) -> None:
    service = serve(tmp_path, says({"version": "1.1", "result": []}))
    result = await call(service, "nzbget_queue", {"instance": "nope"})
    assert result.is_error
    [entry] = service._db.recent_activity()
    assert (entry.outcome, entry.reason) == ("error", "unknown instance")


async def test_what_nzbget_says_is_never_in_the_error_the_client_sees(tmp_path: Path) -> None:
    secret = "secret-message-from-nzbget-9"
    answer = {"version": "1.1", "error": {"name": "JSONRPCError", "code": 7, "message": secret}}
    service = serve(tmp_path, says(answer))
    result = await call(service, "nzbget_transfer", {"instance": "usenet"})
    assert result.is_error
    shown = json.dumps([c.model_dump(mode="json") for c in result.content])
    assert secret not in shown
    assert "code 7" in shown
