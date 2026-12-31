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
has been replaced, or the transport is switched off (#12). A change of the token's tier ends only
the streams a client listens on, and tells a client that listens for changes of the tool list of
one first; a call in progress is finished and answered.
A POST to ``/mcp`` whose body is not complete :data:`MCP_BODY_SECONDS` after it began is answered
with 408 and given up (#449).
"""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable, MutableMapping
from contextlib import asynccontextmanager
from typing import Any, Final

import anyio
import anyio.to_thread
from mcp.server.auth.middleware.bearer_auth import AuthenticatedUser
from mcp.server.auth.provider import AccessToken
from mcp.server.streamable_http_manager import StreamableHTTPSessionManager
from mcp.server.transport_security import TransportSecuritySettings
from starlette.types import ASGIApp, Receive, Scope, Send

from mcparr.applog import REFUSAL_LOG_SECONDS, CoalescedLog
from mcparr.config import host_without_port, normalized_origin
from mcparr.db import Database, DatabaseError
from mcparr.runtime import Runtime
from mcparr.stop import ANSWERED_KEY
from mcparr.token_watch import TokenWatch
from mcparr.tokens import Token, TokenSet, UseClock
from mcparr.web.api import SECURITY_HEADERS
from mcparr.writes.tiers import LIVE_TOKENS_KEY, LiveTokens

MCP_PATH: Final = "/mcp"
# A POST to /mcp must be complete this long after it began, counted for the whole body, not from
# the last byte: an MCP request is one small JSON message, so a working client needs far less. A
# client that sends a head and not the body would otherwise hold its request, and a stop, without
# limit (#449).
MCP_BODY_SECONDS: Final = 30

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
# For a token that was made and has expired: only a holder of its value sees this answer
# (RFC 6750).
_EXPIRED_CHALLENGE: Final = [
    (
        b"www-authenticate",
        b'Bearer realm="mcparr", error="invalid_token", error_description="token expired"',
    )
]
_CLOSE: Final = [(b"connection", b"close")]
_LIST_CHANGED: Final = "notifications/tools/list_changed"
_ACKNOWLEDGED: Final = b"notifications/subscriptions/acknowledged"
_SUBSCRIPTION_ID: Final = "io.modelcontextprotocol/subscriptionId"


def _event(params: dict[str, Any] | None = None) -> bytes:
    """The server-sent event that says the tool list changed."""
    message: dict[str, Any] = {"jsonrpc": "2.0", "method": _LIST_CHANGED}
    if params is not None:
        message["params"] = params
    data = json.dumps(message, separators=(",", ":"))
    return f"event: message\r\ndata: {data}\r\n\r\n".encode()


def _subscription(body: bytes) -> tuple[bool, bytes | None]:
    """Whether ``body`` acknowledges a subscription, and the event that tells it the tool list
    changed, or None where it did not ask to hear of that."""
    if _ACKNOWLEDGED not in body:
        return False, None
    for line in body.splitlines():
        if not line.startswith(b"data:"):
            continue
        try:
            message = json.loads(line[5:])
            if message["method"].encode() != _ACKNOWLEDGED:
                continue
            params = message["params"]
            if params["notifications"].get("toolsListChanged") is not True:
                return True, None
            meta = {_SUBSCRIPTION_ID: params["_meta"][_SUBSCRIPTION_ID]}
            return True, _event({"_meta": meta})
        except (ValueError, KeyError, TypeError, AttributeError):
            return False, None
    return False, None


class _RefusalLog(CoalescedLog):
    """Logs ``request refused: <reason>`` at most once per :data:`REFUSAL_LOG_SECONDS` for each
    reason. The refusals in between are counted, and the next line says how many there were."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        super().__init__(_log, REFUSAL_LOG_SECONDS, clock)

    def __call__(self, message: str) -> bool:
        return super().__call__(f"request refused: {message}")


class HttpApp:
    """The ASGI application served on MCParr's port."""

    def __init__(
        self,
        server: Any,
        runtime: Callable[[], Runtime],
        web: ASGIApp | None = None,
        db: Database | None = None,
        clock: Callable[[], float] = time.time,
        tokens: Callable[[], TokenSet] | None = None,
    ) -> None:
        self._runtime = runtime
        # The tokens in force are read apart from the configuration, so a configuration that
        # fails to reload cannot keep a revoked token alive (#464). A server passes its own
        # watch, which its web interface refreshes before it answers.
        if tokens is None:
            watch = TokenWatch(runtime().watched[0].parent)
            tokens = lambda: watch.current  # noqa: E731 - a closure over the watch
        self._tokens: Callable[[], TokenSet] = tokens
        self._web = web
        self._refused = _RefusalLog()
        # Where a token's last use is written, at most once a minute for each token (#464).
        self._db = db
        self._clock = clock
        self._use = UseClock()
        # The last uses not written yet, by token, and whether a task is writing them: one write
        # waits at a time, whatever the number of tokens (a locked database holds one, not 32).
        self._pending_use: dict[str, float] = {}
        self._writing_use = False
        self._use_log = CoalescedLog(_log, REFUSAL_LOG_SECONDS)
        self._tasks: anyio.abc.TaskGroup | None = None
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
        from mcparr.kinds import lidarr, mediabrowser

        async with anyio.create_task_group() as tasks:
            self._tasks = tasks
            try:
                async with self.manager.run():
                    yield
            finally:
                self._tasks = None
                tasks.cancel_scope.cancel()
                lidarr.forget_albums()
                mediabrowser.forget_scans()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http":
            await self._other(scope, receive, send)
            return
        started = False
        # Set when the response is written to the end, or the request is over otherwise: a stop
        # that ended a tool call lets the server go on when the call's answer is out (#552).
        answered = anyio.Event()
        scope[ANSWERED_KEY] = answered

        async def tracked(message: MutableMapping[str, Any]) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)
            if message["type"] == "http.response.body" and not message.get("more_body", False):
                answered.set()

        try:
            await self._request(scope, receive, tracked)
        except anyio.get_cancelled_exc_class():
            # Cancelled from outside: uvicorn gives up on a request still open when a stop's time
            # for it is up. Said as "going away", not left to be answered 500 as a failure of the
            # server (#492). Any other exception is not caught here and stays what it was.
            if not started:
                with anyio.CancelScope(shield=True):
                    await _respond(send, 503, "MCParr is stopping\n", _CLOSE)
            raise
        finally:
            answered.set()

    async def _other(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "lifespan":
            await self._lifespan(receive, send)
            return
        await send({"type": "websocket.close", "code": 1008})

    async def _request(self, scope: Scope, receive: Receive, send: Send) -> None:
        refusal = self._gate(scope)
        if refusal is None:
            runtime = self._runtime()
            url_base = self.url_base
            path: str = scope.get("path", "")
            if path == f"{url_base}{MCP_PATH}":
                token = self._mcp_auth(scope, runtime)
                if isinstance(token, Token):
                    # The MCP library keeps a session for the principal that opened it, and
                    # answers another's request for it as it answers an unknown session: 404, so
                    # a client begins a new one. The principal is the token and its hash, so a
                    # replaced ``default`` is another. The value itself is never put in the scope.
                    scope["user"] = AuthenticatedUser(
                        AccessToken(token="", client_id=token.principal, scopes=[])
                    )
                    # Where a call reads the token's tier from: the tokens in force then.
                    scope[LIVE_TOKENS_KEY] = LiveTokens(self._tokens, self._clock)
                    # What Activity records for the call: the id, and the name it has now.
                    scope["mcparr.token"] = (token.id, token.name)
                    self._note_use(token)
                    await self._serve_mcp(scope, receive, send, token)
                    return
                refusal = token
            elif self._web is not None and (path == url_base or path.startswith(f"{url_base}/")):
                await self._web({**scope, "root_path": url_base}, receive, send)
                return
            else:
                refusal = 404, "Not found\n", []
        status, text, headers = refusal
        await _respond(send, status, text, headers)

    def _note_use(self, token: Token) -> None:
        """Write the token's last use, if a minute has passed since it was last written. Runs as a
        task of the server, so a slow disk holds up no call, and a failure refuses none."""
        if self._db is None or self._tasks is None:
            return
        now = self._clock()
        if self._use.due(token.id, now):
            self._pending_use[token.id] = now
            if not self._writing_use:
                self._writing_use = True
                self._tasks.start_soon(self._record_use, self._db)

    async def _record_use(self, db: Database) -> None:
        try:
            while self._pending_use:
                batch, self._pending_use = self._pending_use, {}
                try:
                    # A stop must not wait for a locked database (up to the busy timeout):
                    # the worker thread is let go, and its write ends or fails by itself.
                    await anyio.to_thread.run_sync(db.touch_tokens, batch, abandon_on_cancel=True)
                except DatabaseError:
                    # Not tried again before the next minute: the uses are dropped.
                    self._use_log("the time a token was last used could not be written")
        finally:
            self._writing_use = False

    async def _serve_mcp(self, scope: Scope, receive: Receive, send: Send, admitted: Token) -> None:
        """The MCP request, ended at its next message if by then the token it was let in with no
        longer holds (or the transport is off; one switched off and on again between two
        messages is not noticed): a stream opened before a rotation
        does not go on serving the old token (#12). The MCP SDK's event streams carry a ping every
        15 seconds (sse-starlette's default), so even a quiet one ends within that.

        A change of the token's tier ends only a stream the client listens on: the event stream
        of a GET, or of a subscription. It ends with the event that says the tool list changed
        (for a subscription, if it asked for that), as that stream could not carry it afterwards.
        Every other response is sent in full: an answer that says what a call did must not be
        lost.

        A client is not always told. One that has no such stream open at the moment of the change
        (between two streams, say), and one whose tier is changed and changed back between two
        messages, hears nothing; the list it asks for next is built for the tier it has then."""
        started = closed = events = listening = False
        notice: bytes | None = None
        # Only a POST has a body that MCP waits for: a GET opens a stream, a DELETE ends a session.
        waiting = scope.get("method") == "POST"
        request = anyio.CancelScope()

        async def counted() -> MutableMapping[str, Any]:
            nonlocal waiting
            message: MutableMapping[str, Any] = await receive()
            if message["type"] != "http.request" or not message.get("more_body", False):
                waiting = False
            return message

        async def body_deadline() -> None:
            nonlocal started
            await anyio.sleep(MCP_BODY_SECONDS)
            if not waiting:
                return
            self._refused("MCP request body not complete in time")
            try:
                if not started:
                    started = True
                    await _respond(send, 408, "Request body not received in time\n", _CLOSE)
            finally:
                request.cancel()

        async def guarded(message: MutableMapping[str, Any]) -> None:
            nonlocal started, closed, events, listening, notice
            if closed:
                return
            current = self._runtime()
            enabled = current.config.server.http_transport.enabled
            why = self._tokens().current(admitted, self._clock()) if enabled else None
            if enabled and (why is None or (why == "tier changed" and not listening)):
                if message["type"] == "http.response.start":
                    started = True
                    events = message.get("status") == 200 and any(
                        name.lower() == b"content-type" and value.startswith(b"text/event-stream")
                        for name, value in message.get("headers", [])
                    )
                    if events and scope.get("method") == "GET":
                        listening, notice = True, _event()
                elif events and not listening:
                    listening, notice = _subscription(message.get("body", b""))
                await send(message)
                return
            closed = True
            # The last message is sent before the request is cancelled, so the cancel cannot
            # cut it off while the client is slow to read.
            try:
                if not enabled:
                    self._refused("MCP transport switched off while a response was open")
                else:
                    self._refused(f"bearer token {why} while a response was open ({admitted.name})")
                if started:
                    if why == "tier changed" and notice is not None:
                        await send(
                            {"type": "http.response.body", "body": notice, "more_body": True}
                        )
                    await send({"type": "http.response.body", "body": b"", "more_body": False})
                elif not enabled:
                    await _respond(send, 404, "Not found\n", [])
                elif why == "expired":
                    await _respond(send, 401, "Bearer token expired\n", _EXPIRED_CHALLENGE)
                else:
                    await _respond(send, 401, "Bearer token required\n", _CHALLENGE)
            finally:
                request.cancel()

        async with anyio.create_task_group() as limit:
            limit.start_soon(body_deadline)
            with request:
                await self.manager.handle_request(scope, counted, guarded)
            limit.cancel_scope.cancel()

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

    def _mcp_auth(self, scope: Scope, runtime: Runtime) -> Token | _Refusal:
        """The check of ``/mcp``: the token the request carries, or why it is refused. A refusal
        says the same for a value that is wrong and for one whose token was revoked (its hash is
        gone, so they cannot be told apart); it says more only to a holder of a token that has
        expired."""
        if not runtime.config.server.http_transport.enabled:
            return 404, "Not found\n", []
        required: _Refusal = (401, "Bearer token required\n", _CHALLENGE)
        authorization = _header(scope, b"authorization")
        if len(authorization) != 1:
            return required
        scheme, _, presented = authorization[0].partition(" ")
        if scheme.lower() != "bearer":
            self._refused("bearer token missing or wrong")
            return required
        # Only the spaces and tabs HTTP allows around a value: a token is never padded with other
        # characters (a no-break space) and still accepted (#12).
        found = self._tokens().match(presented.strip(" \t"), self._clock())
        if found.token is None:
            self._refused(
                "bearer token names a token that is not on the list"
                if found.unlisted
                else "bearer token missing or wrong"
            )
            return required
        if found.expired:
            self._refused(f"bearer token expired ({found.token.name})")
            return 401, "Bearer token expired\n", _EXPIRED_CHALLENGE
        return found.token
