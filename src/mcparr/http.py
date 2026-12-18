"""The HTTP port (PRD section 8): Host and Origin allowlists, and MCP at ``/mcp``.

Every request passes, in this order:

1. the Host allowlist, against DNS rebinding: the ``Host`` header, its port removed, must be on the
   list; a request without one is refused;
2. the Origin allowlist: a request with an ``Origin`` header not on the list is refused with 403;
   a request without one (a non-browser MCP client) goes on;
3. for ``{url_base}/mcp``: the HTTP transport must be switched on, and the request must carry
   ``Authorization: Bearer <token>`` matching the hash in the credential file;
4. everything else under ``{url_base}`` goes to the web interface (:mod:`mcparr.web.api`), which
   has its own login; the bearer token opens nothing there (R7).

Paths outside the URL base are not found. The allowlists and the token are read from the running
configuration on every request, so a reload applies at once. An MCP response still open (a client's
event stream) ends at the next message it would carry if by then the token it was let in with
has been replaced or the transport is switched off (#12).
"""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator, Callable, MutableMapping
from contextlib import asynccontextmanager
from typing import Any, Final

import anyio
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from mcparr.config import host_without_port, normalized_origin
from mcparr.runtime import Runtime
from mcparr.web.api import SECURITY_HEADERS

MCP_PATH: Final = "/mcp"

_log = logging.getLogger("mcparr.http")


def _header(scope: Scope, name: bytes) -> list[str]:
    return [v.decode("latin-1") for k, v in scope.get("headers", []) if k.lower() == name]


async def _respond(send: Send, status: int, text: str, headers: list[tuple[bytes, bytes]]) -> None:
    body = text.encode("utf-8")
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"text/plain; charset=utf-8"),
                (b"content-length", str(len(body)).encode("ascii")),
                (b"cache-control", b"no-store"),
                *SECURITY_HEADERS,
                *headers,
            ],
        }
    )
    await send({"type": "http.response.body", "body": body})


type _Refusal = tuple[int, str, list[tuple[bytes, bytes]]]

_CHALLENGE: Final = [(b"www-authenticate", b'Bearer realm="mcparr"')]

# A refusal is logged at most once a minute for each reason: anyone who can reach the port can be
# refused, and every log line is a row written to the shared database (#12).
REFUSAL_LOG_SECONDS: Final = 60.0


class _RefusalLog:
    """Logs ``request refused: <reason>`` at most once per :data:`REFUSAL_LOG_SECONDS` for each
    reason. The refusals in between are counted, and the next line says how many there were."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        self._last: dict[str, tuple[float, int]] = {}

    def __call__(self, reason: str) -> None:
        now = self._clock()
        logged = self._last.get(reason)
        if logged is not None and now - logged[0] < REFUSAL_LOG_SECONDS:
            self._last[reason] = (logged[0], logged[1] + 1)
            return
        more = logged[1] if logged is not None else 0
        if more:
            _log.warning("request refused: %s (and %d more since the last such line)", reason, more)
        else:
            _log.warning("request refused: %s", reason)
        self._last[reason] = (now, 0)


class HttpApp:
    """The ASGI application served on MCParr's port."""

    def __init__(
        self, server: Any, runtime: Callable[[], Runtime], web: ASGIApp | None = None
    ) -> None:
        self._runtime = runtime
        self._web = web
        self._refused = _RefusalLog()
        # Like the bind address and port, the URL base is read once, at start (PRD section 7): a
        # reload that moved it would cut off the page that saved it, and every MCP client.
        self.url_base = runtime().config.server.url_base
        # Host and Origin are checked here, for the whole port, against MCParr's own lists.
        self.manager = StreamableHTTPSessionManager(
            app=server,
            security_settings=TransportSecuritySettings(enable_dns_rebinding_protection=False),
        )

    @asynccontextmanager
    async def lifespan(self) -> AsyncIterator[None]:
        async with self.manager.run():
            yield

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope["type"] != "http":
            await send({"type": "websocket.close", "code": 1008})
            return
        refusal = self._gate(scope)
        if refusal is None:
            runtime = self._runtime()
            url_base = self.url_base
            path: str = scope.get("path", "")
            if path == f"{url_base}{MCP_PATH}":
                refusal = self._mcp_refusal(scope, runtime)
                if refusal is None:
                    await self._serve_mcp(scope, receive, send, runtime)
                    return
            elif self._web is not None and (path == url_base or path.startswith(f"{url_base}/")):
                await self._web({**scope, "root_path": url_base}, receive, send)
                return
            else:
                refusal = 404, "Not found\n", []
        status, text, headers = refusal
        await _respond(send, status, text, headers)

    async def _serve_mcp(
        self, scope: Scope, receive: Receive, send: Send, runtime: Runtime
    ) -> None:
        """The MCP request, ended at its next message if by then the token it was let in with is no
        longer the token (or the transport is off; one switched off and on again between two
        messages is not noticed): a stream opened before a rotation
        does not go on serving the old token (#12). The MCP SDK's event streams carry a ping every
        15 seconds (sse-starlette's default), so even a quiet one ends within that."""
        admitted = runtime.credentials.mcp_token_sha256
        started = closed = False
        with anyio.CancelScope() as request:

            async def guarded(message: MutableMapping[str, Any]) -> None:
                nonlocal started, closed
                if closed:
                    return
                current = self._runtime()
                enabled = current.config.server.http_transport.enabled
                if enabled and current.credentials.mcp_token_sha256 == admitted:
                    started = started or message["type"] == "http.response.start"
                    await send(message)
                    return
                closed = True
                # The last message is sent before the request is cancelled, so the cancel cannot
                # cut it off while the client is slow to read.
                try:
                    if not enabled:
                        self._refused("MCP transport switched off while a response was open")
                    else:
                        self._refused("bearer token replaced while a response was open")
                    if started:
                        await send({"type": "http.response.body", "body": b"", "more_body": False})
                    elif not enabled:
                        await _respond(send, 404, "Not found\n", [])
                    else:
                        await _respond(send, 401, "Bearer token required\n", _CHALLENGE)
                finally:
                    request.cancel()

            await self.manager.handle_request(scope, receive, guarded)

    async def _lifespan(self, receive: Receive, send: Send) -> None:
        await receive()
        async with self.lifespan():
            await send({"type": "lifespan.startup.complete"})
            await receive()
        await send({"type": "lifespan.shutdown.complete"})

    def _gate(self, scope: Scope) -> _Refusal | None:
        """The Host and Origin allowlists, for every path on the port."""
        runtime = self._runtime()
        hosts = _header(scope, b"host")
        host = host_without_port(hosts[0]) if len(hosts) == 1 else None
        if host is None or host not in runtime.allowed_hosts.values:
            self._refused("Host not on the allowlist")
            return 403, "Host not allowed\n", []
        origins = _header(scope, b"origin")
        if origins:
            origin = normalized_origin(origins[0]) if len(origins) == 1 else None
            if origin is None or origin not in runtime.allowed_origins.values:
                self._refused("Origin not on the allowlist")
                return 403, "Origin not allowed\n", []
        return None

    def _mcp_refusal(self, scope: Scope, runtime: Runtime) -> _Refusal | None:
        if not runtime.config.server.http_transport.enabled:
            return 404, "Not found\n", []
        challenge = _CHALLENGE
        authorization = _header(scope, b"authorization")
        if len(authorization) != 1:
            return 401, "Bearer token required\n", challenge
        scheme, _, token = authorization[0].partition(" ")
        # Only the spaces and tabs HTTP allows around a value: a token is never padded with other
        # characters (a no-break space) and still accepted (#12).
        if scheme.lower() != "bearer" or not runtime.credentials.mcp_token_matches(
            token.strip(" \t")
        ):
            self._refused("bearer token missing or wrong")
            return 401, "Bearer token required\n", challenge
        return None
