"""The end of standard input for a stdio process (#493)."""

from __future__ import annotations

import json
import logging
import os
import subprocess
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import anyio.abc
import pytest
from loop_clock import loop_clock
from mcp.shared.message import SessionMessage
from mcp_types import ErrorData, JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse

from mcparr.stdio_drain import Open, serve_until_answered
from mcparr.stop import GRACE_SECONDS

pytestmark = pytest.mark.anyio


def request(number: int) -> SessionMessage:
    return SessionMessage(JSONRPCRequest(jsonrpc="2.0", id=number, method="tools/call"))


def answer(number: int) -> SessionMessage:
    return SessionMessage(JSONRPCResponse(jsonrpc="2.0", id=number, result={}))


def cancelled(number: int) -> SessionMessage:
    return SessionMessage(
        JSONRPCNotification(
            jsonrpc="2.0", method="notifications/cancelled", params={"requestId": number}
        )
    )


def test_a_request_is_open_until_it_is_answered() -> None:
    held = Open()
    held.read(request(1))
    held.read(request(2))
    assert len(held) == 2
    held.written(answer(1))
    held.written(
        SessionMessage(
            JSONRPCError(jsonrpc="2.0", id=2, error=ErrorData(code=1, message="stopped"))
        )
    )
    assert len(held) == 0


def test_a_request_its_client_cancelled_is_not_waited_for() -> None:
    held = Open()
    held.read(request(5))
    held.read(cancelled(5))
    held.read(ValueError("a line that is not JSON"))
    assert len(held) == 0


async def test_nothing_open_is_nothing_to_wait_for() -> None:
    with anyio.fail_after(30):
        assert await Open().settled(GRACE_SECONDS) == 0


async def test_a_request_that_is_not_answered_is_given_up_after_the_time() -> None:
    held = Open()
    held.read(request(1))
    held.read(request(2))
    left: list[int] = []

    async def wait() -> None:
        left.append(await held.settled(GRACE_SECONDS))

    with loop_clock() as clock:
        async with anyio.create_task_group() as group:
            group.start_soon(wait)
            held.written(answer(1))
            await clock.forward(GRACE_SECONDS + 1)
    assert left == [1]


class Pipes:
    """What ``serve_until_answered`` reads and writes, and what the server it runs does."""

    def __init__(self, reads: list[SessionMessage | Exception]) -> None:
        self.reads = reads
        self.written: list[SessionMessage] = []

    async def stdin(self) -> Any:
        send, receive = anyio.create_memory_object_stream[SessionMessage | Exception](
            len(self.reads)
        )
        for message in self.reads:
            send.send_nowait(message)
        await send.aclose()  # the end of input
        return receive

    def stdout(self) -> tuple[Any, Any]:
        send, receive = anyio.create_memory_object_stream[SessionMessage](100)
        return send, receive


async def _serve(
    reads: list[SessionMessage | Exception],
    run: Callable[[Any, Any], Any],
    seconds: float = GRACE_SECONDS,
) -> list[SessionMessage]:
    pipes = Pipes(reads)
    stdin = await pipes.stdin()
    out_send, out_receive = pipes.stdout()
    await serve_until_answered(stdin, out_send, run, seconds=seconds)
    pipes.written = []
    async with out_receive:
        async for message in out_receive:
            pipes.written.append(message)
    return pipes.written


def _answering_server(delay_ids: set[int] | None = None) -> Callable[[Any, Any], Any]:
    """A server as the library's is at the end of input: it answers each request on a task of its
    own, and when its read stream ends it cancels those that are still running."""

    async def run(read: Any, write: Any) -> None:
        async with anyio.create_task_group() as group:

            async def reply(number: int) -> None:
                if delay_ids and number in delay_ids:
                    await anyio.sleep_forever()
                await anyio.sleep(0)
                await write.send(answer(number))

            async with read:
                async for message in read:
                    if isinstance(message, SessionMessage) and isinstance(
                        message.message, JSONRPCRequest
                    ):
                        group.start_soon(reply, int(message.message.id))
            group.cancel_scope.cancel()

    return run


async def test_every_request_read_before_the_end_of_input_is_answered() -> None:
    written = await _serve([request(n) for n in range(1, 8)], _answering_server())
    assert sorted(m.message.id for m in written if isinstance(m.message, JSONRPCResponse)) == list(
        range(1, 8)
    )


async def test_requests_that_cannot_finish_are_cut_off_with_one_line_that_counts_them(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    with loop_clock() as clock:
        result: list[list[SessionMessage]] = []

        async def go() -> None:
            result.append(
                await _serve([request(n) for n in range(1, 5)], _answering_server({3, 4}))
            )

        async with anyio.create_task_group() as group:
            group.start_soon(go)
            for _ in range(1000):
                if result:
                    break
                await clock.forward(1)
                await anyio.sleep(0.001)
    assert sorted(m.message.id for m in result[0] if isinstance(m.message, JSONRPCResponse)) == [
        1,
        2,
    ]
    lines = [r.getMessage() for r in caplog.records if r.name == "mcparr.stop"]
    assert lines == [
        "stop cut something off: standard input closed with 2 requests not answered after 3 seconds"
    ]


async def test_an_input_that_ends_with_nothing_open_ends_the_server_at_once(
    caplog: pytest.LogCaptureFixture,
) -> None:
    caplog.set_level(logging.WARNING)
    with anyio.fail_after(30):
        written = await _serve([], _answering_server())
    assert written == []
    assert [r for r in caplog.records if r.name == "mcparr.stop"] == []


def _batch(count: int) -> bytes:
    lines: list[dict[str, Any]] = [
        {
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            },
        },
        {"jsonrpc": "2.0", "method": "notifications/initialized"},
    ]
    lines += [
        {
            "jsonrpc": "2.0",
            "id": 10 + n,
            "method": "tools/call",
            "params": {"name": "stack_health", "arguments": {}},
        }
        for n in range(count)
    ]
    return ("\n".join(json.dumps(line) for line in lines) + "\n").encode()


def test_a_batch_piped_into_a_stdio_process_is_answered_whole(tmp_path: Path) -> None:
    # Before #493 only the first two or three of twenty calls were answered, the others never.
    env = {**os.environ, "MCPARR_DATA_DIR": str(tmp_path)}
    done = subprocess.run(
        [sys.executable, "-m", "mcparr", "--stdio"],
        input=_batch(20),
        env=env,
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0
    replies = [json.loads(line) for line in done.stdout.decode().splitlines() if line.strip()]
    # A call cut off at the end of input gets an error with its id: that is not an answer.
    answered = [r["id"] for r in replies if "result" in r and r["id"] >= 10]
    assert sorted(answered) == list(range(10, 30))
