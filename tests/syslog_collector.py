"""Fake syslog collectors for the log export tests: TCP (optionally TLS) and UDP, on 127.0.0.1."""

from __future__ import annotations

import ssl
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import anyio
from anyio.abc import ByteStream, Listener, SocketAttribute
from anyio.streams.tls import TLSListener


@dataclass
class Collected:
    port: int
    data: bytearray = field(default_factory=bytearray)
    datagrams: list[bytes] = field(default_factory=list)
    connections: int = 0

    def lines(self) -> list[bytes]:
        """Newline-framed records."""
        return bytes(self.data).split(b"\n")[:-1]

    def counted(self) -> list[bytes]:
        """Octet-counted records."""
        records, rest = [], bytes(self.data)
        while rest:
            length, _, rest = rest.partition(b" ")
            records.append(rest[: int(length)])
            rest = rest[int(length) :]
        return records


@asynccontextmanager
async def tcp_collector(
    port: int = 0, tls: ssl.SSLContext | None = None
) -> AsyncIterator[Collected]:
    tcp = await anyio.create_tcp_listener(local_host="127.0.0.1", local_port=port)
    collected = Collected(port=tcp.extra(SocketAttribute.local_port))  # noqa: S610

    async def handle(client: ByteStream) -> None:
        collected.connections += 1
        async with client:
            try:
                async for chunk in client:
                    collected.data += chunk
            except (anyio.BrokenResourceError, ssl.SSLError):
                return

    listener: Listener[Any] = (
        tcp if tls is None else TLSListener(tcp, tls, standard_compatible=False)
    )
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(listener.serve, handle)
            try:
                yield collected
            finally:
                group.cancel_scope.cancel()
    finally:
        await listener.aclose()


@asynccontextmanager
async def udp_collector() -> AsyncIterator[Collected]:
    sock = await anyio.create_udp_socket(local_host="127.0.0.1")
    collected = Collected(port=sock.extra(SocketAttribute.local_port))  # noqa: S610

    async def receive() -> None:
        async for packet, _ in sock:
            collected.datagrams.append(packet)

    try:
        async with anyio.create_task_group() as group:
            group.start_soon(receive)
            try:
                yield collected
            finally:
                group.cancel_scope.cancel()
    finally:
        await sock.aclose()


async def until(condition: Callable[[], bool], seconds: float = 10.0) -> None:
    with anyio.fail_after(seconds):
        while not condition():
            await anyio.sleep(0.02)
