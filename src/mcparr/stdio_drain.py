"""The end of standard input for a stdio process (#493).

The MCP specification says that the client ends a stdio server by "closing the input stream to the
child process", then waits for it to exit (Lifecycle, Shutdown, stdio:
https://modelcontextprotocol.io/specification/2025-11-25/basic/lifecycle#shutdown, read
2026-12-24). It says nothing about requests the server has read and not yet answered. The MCP
library ends the connection at once when its read stream closes and cancels what is in flight,
and a request it has not started on yet is dropped without a word.

A client that writes several requests and then closes its input, as a script that pipes a batch of
calls does, expects an answer to each. So the server's reading side is held open after the end of
input until every request read has been answered, for at most :data:`~mcparr.stop.GRACE_SECONDS`
(the time a stop gives to open requests); whatever is still open then is cut off, with one line in
the log that says how many. When nothing is open, there is nothing to wait for.
"""

from __future__ import annotations

import logging
from typing import Any, Final

import anyio
import anyio.abc
from mcp.shared.message import SessionMessage
from mcp_types import JSONRPCError, JSONRPCNotification, JSONRPCRequest, JSONRPCResponse

from mcparr.stop import GRACE_SECONDS

_log = logging.getLogger("mcparr.stop")

CANCELLED: Final = "notifications/cancelled"


class Open:
    """The requests that were read and have not been answered."""

    def __init__(self) -> None:
        self._ids: set[str | int] = set()
        self._changed = anyio.Event()

    def __len__(self) -> int:
        return len(self._ids)

    def read(self, message: SessionMessage | Exception) -> None:
        if isinstance(message, Exception):
            return
        body = message.message
        if isinstance(body, JSONRPCRequest):
            self._ids.add(body.id)
        elif isinstance(body, JSONRPCNotification) and body.method == CANCELLED:
            # A request its client cancelled is never answered: nothing is waited for.
            params: Any = body.params
            if isinstance(params, dict):
                self._settle(params.get("requestId"))

    def written(self, message: SessionMessage) -> None:
        body = message.message
        if isinstance(body, JSONRPCResponse | JSONRPCError):
            self._settle(body.id)

    def _settle(self, request_id: object) -> None:
        if isinstance(request_id, str | int) and request_id in self._ids:
            self._ids.discard(request_id)
            self._changed.set()
            self._changed = anyio.Event()

    async def settled(self, seconds: float = GRACE_SECONDS) -> int:
        """Wait until nothing is open, at most ``seconds``; the number still open."""
        with anyio.move_on_after(seconds):
            while self._ids:
                await self._changed.wait()
        return len(self._ids)


async def serve_until_answered(
    read_stream: anyio.abc.ObjectReceiveStream[SessionMessage | Exception],
    write_stream: anyio.abc.ObjectSendStream[SessionMessage],
    run: Any,
    *,
    seconds: float = GRACE_SECONDS,
) -> None:
    """``await run(read, write)`` on streams between ``run`` and the real ones, which end the
    reading side only when every request read has been answered, or after ``seconds``."""
    open_requests = Open()
    into_run, run_reads = anyio.create_memory_object_stream[SessionMessage | Exception](0)
    run_writes, out_of_run = anyio.create_memory_object_stream[SessionMessage](0)

    reading = anyio.CancelScope()

    async def forward_in() -> None:
        with reading, into_run:
            async for message in read_stream:
                open_requests.read(message)
                await into_run.send(message)
            # The end of input: the library ends the connection once this side is closed.
            left = await open_requests.settled(seconds)
            if left:
                _log.warning(
                    "stop cut something off: standard input closed with %d requests not answered "
                    "after %g seconds",
                    left,
                    seconds,
                )

    async def forward_out() -> None:
        async with write_stream, out_of_run:
            try:
                async for message in out_of_run:
                    await write_stream.send(message)
                    open_requests.written(message)
            except (anyio.BrokenResourceError, anyio.ClosedResourceError):
                # The client has gone: the library finds its own writes refused, as it does when
                # it writes to standard output itself.
                return

    async with anyio.create_task_group() as group:
        group.start_soon(forward_in)
        group.start_soon(forward_out)
        try:
            await run(run_reads, run_writes)
        finally:
            await run_writes.aclose()
            await run_reads.aclose()
        # What the server wrote has been handed to standard output when its writing side is
        # closed, and the loop of ``forward_out`` ends: only the reading side is cut short.
        reading.cancel()
