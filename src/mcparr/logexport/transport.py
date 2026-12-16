"""Connections to a syslog destination (PRD section 8): UDP; TCP with RFC 6587 newline framing or
octet counting; or TLS (RFC 5425), with octet counting and certificate checks on by default.

Every connect and send has a timeout, so a collector that stops reading cannot hold the exporter
forever. A stream transport is checked for a peer that closed before each batch, so records are
not written into a connection that is already gone.
"""

from __future__ import annotations

import os
import socket
import ssl
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Final

import anyio
from anyio.abc import ByteStream, ConnectedUDPSocket, SocketAttribute

from mcparr.config import Framing, LogDestination, SyslogTransport
from mcparr.files import FileTooLargeError, read_regular

CONNECT_SECONDS: Final = 10.0
SEND_SECONDS: Final = 10.0
CLOSE_SECONDS: Final = 2.0
MAX_CA_FILE_BYTES: Final = 1024 * 1024

# What a failing destination raises: refused, unreachable, a bad certificate (ssl.SSLError is an
# OSError), a timeout, a peer that closed, or a CA file that cannot be read.
EXPORT_ERRORS: Final = (
    OSError,
    TimeoutError,
    anyio.BrokenResourceError,
    anyio.ClosedResourceError,
    anyio.EndOfStream,
    FileTooLargeError,
    UnicodeDecodeError,
)


def tls_context(destination: LogDestination) -> ssl.SSLContext:
    """Certificate and host name checks on unless switched off; an extra CA if one is named."""
    cadata = None
    if destination.tls_ca_file is not None:
        cadata = read_regular(Path(destination.tls_ca_file), MAX_CA_FILE_BYTES).decode("ascii")
    context = ssl.create_default_context(cadata=cadata)
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if not destination.tls_verify:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


class Connection:
    def __init__(self, stream: ByteStream | ConnectedUDPSocket, framing: Framing | None) -> None:
        self._stream = stream
        self.framing = framing

    async def send(self, data: bytes) -> None:
        with anyio.fail_after(SEND_SECONDS):
            await self._stream.send(data)

    def closed_by_peer(self) -> bool:
        """True if a stream peer has closed. A collector never sends, so any data (a TLS
        close_notify, say) counts as closing. Peeks without reading or waiting."""
        if self.framing is None:
            return False
        # anyio's typed attribute lookup (S610 is about Django's QuerySet.extra). asyncio hands
        # out a wrapper without recv, so the peek goes through a duplicate of its descriptor.
        raw = self._stream.extra(SocketAttribute.raw_socket)  # noqa: S610
        try:
            with socket.socket(fileno=os.dup(raw.fileno())) as probe:
                probe.recv(1, socket.MSG_PEEK | socket.MSG_DONTWAIT)
        except BlockingIOError:
            return False
        except OSError:
            return True
        return True


@asynccontextmanager
async def connect(destination: LogDestination) -> AsyncIterator[Connection]:
    host, port = destination.host, destination.effective_port
    stream: ByteStream | ConnectedUDPSocket
    with anyio.fail_after(CONNECT_SECONDS):
        if destination.transport is SyslogTransport.UDP:
            stream = await anyio.create_connected_udp_socket(host, port)
            framing = None
        elif destination.transport is SyslogTransport.TCP:
            stream = await anyio.connect_tcp(host, port)
            framing = destination.effective_framing
        else:
            stream = await anyio.connect_tcp(
                host,
                port,
                tls=True,
                ssl_context=tls_context(destination),
                tls_hostname=host,
                # Close the socket at once, rather than wait for the peer's close_notify.
                tls_standard_compatible=False,
            )
            framing = destination.effective_framing
    try:
        yield Connection(stream, framing)
    finally:
        with anyio.move_on_after(CLOSE_SECONDS, shield=True):
            await stream.aclose()
