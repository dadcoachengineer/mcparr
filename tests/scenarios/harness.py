"""A real :class:`~mcparr.service.McpService` over the made-up world, called as a client would.

``Stack.build`` writes a configuration with one instance of every app in ``apps.py``, binds each
credential to its address, and gives the service an httpx mock transport that tells the apps apart
by host. No socket is opened. ``Stack.call`` is a tool call through the MCP client, so the request
list, the masking and the text are the real ones.
"""

from __future__ import annotations

import json
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import yaml
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.kinds import qbittorrent as qbittorrent_kind
from mcparr.runtime import load_runtime
from mcparr.service import McpService
from scenarios.apps import ALL_APPS
from scenarios.apps_base import App
from scenarios.world import NOW, World

# What an app does instead of answering, for the stress tests.
type Misbehaviour = Callable[[httpx.Request], Awaitable[httpx.Response] | httpx.Response]


@dataclass
class Reply:
    """What a client gets from one call."""

    tool: str
    arguments: dict[str, Any]
    error: bool
    text: str
    data: dict[str, Any]

    @property
    def dump(self) -> str:
        """Everything the client reads, as one text."""
        return self.text + "\n" + json.dumps(self.data, ensure_ascii=False)


_CLOCKS = [0]
_REAL_NOW = qbittorrent_kind._now


@contextmanager
def world_clock() -> Iterator[None]:
    """MCParr's qBittorrent checks the app's ``Date`` against its own clock: set it to NOW.

    Calls may overlap, so the clock goes back only when the last of them ends."""
    _CLOCKS[0] += 1
    qbittorrent_kind._now = lambda: NOW.timestamp()
    try:
        yield
    finally:
        _CLOCKS[0] -= 1
        if not _CLOCKS[0]:
            qbittorrent_kind._now = _REAL_NOW


@dataclass
class Stack:
    world: World
    service: McpService
    db: Database
    apps: dict[str, App]
    servers: dict[str, Callable[[httpx.Request], httpx.Response]] = field(default_factory=dict)
    sent: list[httpx.Request] = field(default_factory=list)
    # By host: what to do instead of answering from the world.
    broken: dict[str, Misbehaviour] = field(default_factory=dict)
    _open: Client | None = field(default=None, repr=False)

    @classmethod
    def build(cls, tmp_path: Path, world: World, apps: Mapping[str, App] | None = None) -> Stack:
        chosen = dict(ALL_APPS if apps is None else apps)
        instances: list[dict[str, Any]] = []
        env: dict[str, str] = {}
        db = Database(tmp_path / "mcparr.db")
        for app in chosen.values():
            entry: dict[str, Any] = {"kind": app.kind, "name": app.instance}
            if app.url:
                entry["url"] = app.url
            credential: dict[str, Any] = {}
            for part, value in app.credential.items():
                name = f"{app.kind}_{app.instance}_{part}".upper()
                credential[part] = {"env": name}
                env[name] = value
                if app.url:
                    db.confirm_binding(f"env:{name}", app.url)
            if credential:
                entry["credential"] = credential
            options = app.options(tmp_path, world)
            if options:
                entry["options"] = options
            instances.append(entry)
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump(json.loads(json.dumps({"instances": instances}))), encoding="utf-8"
        )
        runtime = load_runtime(
            tmp_path,
            kinds={k: v.schema for k, v in KINDS.items()},
            tools=tool_names(KINDS),
            env=env,
            create_credentials=True,
        )
        stack = cls(world, None, db, chosen)  # type: ignore[arg-type]
        stack.servers = {app.host: app.serve(world) for app in chosen.values()}
        stack.service = McpService(
            runtime=runtime,
            kinds=KINDS,
            db=db,
            health=Health(),
            transport=httpx.MockTransport(stack._route),
        )
        return stack

    async def _route(self, request: httpx.Request) -> httpx.Response:
        self.sent.append(request)
        host = request.url.host
        if host in self.broken:
            answer = self.broken[host](request)
            return await answer if isinstance(answer, Awaitable) else answer
        server = self.servers.get(host)
        if server is None:
            return httpx.Response(404, text="no such app in the world")
        app = next(a for a in self.apps.values() if a.host == host)
        stopped = [
            c for c in self.world.containers if c.name == app.container and c.state != "running"
        ]
        if stopped:
            raise httpx.ConnectError("connection refused", request=request)
        return server(request)

    def _client(self) -> Client:
        return Client(
            self.service.server,
            mode="legacy",
            client_info=types.Implementation(name="scenario", version="1"),
        )

    @asynccontextmanager
    async def session(self) -> AsyncIterator[Stack]:
        """Keep one client open for many calls, as a real assistant does (and faster)."""
        async with self._client() as client:
            self._open = client
            try:
                yield self
            finally:
                self._open = None

    async def call(self, tool: str, **arguments: Any) -> Reply:
        with world_clock():
            return await self._call(tool, **arguments)

    async def _call(self, tool: str, **arguments: Any) -> Reply:
        if self._open is not None:
            result = await self._open.call_tool(tool, arguments)
        else:
            async with self._client() as client:
                result = await client.call_tool(tool, arguments)
        text = "\n".join(c.text for c in result.content if isinstance(c, types.TextContent))
        return Reply(tool, arguments, bool(result.is_error), text, result.structured_content or {})

    def tools(self) -> list[str]:
        return sorted(spec.name for spec in self.service.offered())
