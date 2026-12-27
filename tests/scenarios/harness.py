"""A real :class:`~mcparr.service.McpService` over the made-up world, called as a client would.

``Stack.build`` writes a configuration with one instance of every app in ``apps.py``, binds each
credential to its address, and gives the service an httpx mock transport that tells the apps apart
by host. No socket is opened. ``Stack.call`` is a tool call through the MCP client, so the request
list, the masking and the text are the real ones.
"""

from __future__ import annotations

import json
import re
import sys
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import AbstractContextManager, asynccontextmanager, contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime, tzinfo
from pathlib import Path
from typing import Any, Self
from unittest import mock

import httpx
import mcp_types as types
import yaml
from mcp import Client

from mcparr.cli import tool_names
from mcparr.db import Database, DatabaseError
from mcparr.health import Health
from mcparr.kinds import KINDS, lidarr, mediabrowser
from mcparr.kinds import qbittorrent as qbittorrent_kind
from mcparr.masking_policy import capabilities
from mcparr.runtime import load_runtime
from mcparr.service import McpService
from scenarios.apps import ALL_APPS
from scenarios.apps_base import App
from scenarios.world import NOW, World

# What an app does instead of answering, for the stress tests.
type Misbehavior = Callable[[httpx.Request], Awaitable[httpx.Response] | httpx.Response]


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


# How often one call is made where the database was busy each time: then there is nothing to answer.
BUSY_READS = 3
# The call being served, in the service's task and in the worker threads it starts.
_SERVING: ContextVar[str | None] = ContextVar("scenario_call", default=None)


def _call_key(tool: str, arguments: Mapping[str, Any]) -> str:
    return tool + json.dumps(arguments, sort_keys=True)


def _note_busy_reads(service: McpService, db: Database, busy: dict[str, int]) -> None:
    """Count into ``busy``, for each call, the times a database transaction made to answer it
    failed because the database was busy. The answer then says so, or says less than it would, and
    is not one to compare with another: ``Stack.call`` reads again."""
    connect, run = db._connect, service._run

    @contextmanager
    def noted(**how: Any) -> Iterator[Any]:
        try:
            with connect(**how) as conn:
                yield conn
        except DatabaseError as error:
            key = _SERVING.get()
            if key is not None and "SQLITE_BUSY" in str(error):
                busy[key] = busy.get(key, 0) + 1
            raise

    async def served(spec: Any, arguments: dict[str, Any], *rest: Any) -> Any:
        token = _SERVING.set(_call_key(spec.name, arguments))
        try:
            return await run(spec, arguments, *rest)
        finally:
            _SERVING.reset(token)

    def connect_noted(**how: Any) -> AbstractContextManager[Any]:
        return noted(**how)

    db._connect = connect_noted  # type: ignore[method-assign, assignment]
    service._run = served  # type: ignore[method-assign, assignment]


_REAL_NOW = qbittorrent_kind._now
_CLOCKS = [0]
_SAVED: list[tuple[Any, str, Any]] = []


class _FrozenDatetime(datetime):
    """``datetime`` that says it is NOW, so a kind's "today" is the world's today."""

    @classmethod
    def now(cls, tz: tzinfo | None = None) -> Self:
        moment = NOW.astimezone(tz) if tz is not None else NOW.astimezone().replace(tzinfo=None)
        return cls.fromtimestamp(moment.timestamp(), tz) if tz else cls(*moment.timetuple()[:6])


class _FrozenTime:
    """The ``time`` module, but ``time()`` is NOW. Every other clock (``monotonic``) is real."""

    def time(self) -> float:
        return NOW.timestamp()

    def __getattr__(self, name: str) -> Any:
        return getattr(time, name)


def _kind_modules() -> Iterator[Any]:
    for name, module in sorted(sys.modules.items()):
        if (
            name.startswith("mcparr.kinds.")
            or name in {"mcparr.tools.timeline", "mcparr.snapshots"}
        ) and module:
            yield module


def _kept_list_clock() -> float:
    return NOW.timestamp()


def _freeze() -> None:
    """Every kind reads one clock, the world's. A name a kind binds to the real clock is swapped
    for one that says NOW, found by looking at each kind, so a new kind needs no line here."""
    for module in _kind_modules():
        kept = getattr(module, "datetime", None)
        if isinstance(kept, type) and issubclass(kept, datetime):
            _SAVED.append((module, "datetime", kept))
            module.datetime = _FrozenDatetime
        kept_time = getattr(module, "time", None)
        if kept_time is time or isinstance(kept_time, _FrozenTime):
            _SAVED.append((module, "time", kept_time))
            module.time = _FrozenTime()
        if getattr(module, "_now", None) is time.time:  # ``_now = time.time``, as Deluge's
            _SAVED.append((module, "_now", time.time))
            module._now = _FrozenTime().time
    # The clock a kept list's age is read by stands still: on a slow machine a call that finds the
    # list another call read would else say how many seconds ago that was.
    listing: tuple[Any, ...] = (lidarr, mediabrowser)
    for module in listing:
        _SAVED.append((module, "_clock", module._clock))
        module._clock = _kept_list_clock
    _SAVED.append((qbittorrent_kind, "_now", _REAL_NOW))
    qbittorrent_kind._now = lambda: NOW.timestamp()


def _thaw() -> None:
    while _SAVED:
        module, name, value = _SAVED.pop()
        setattr(module, name, value)


@contextmanager
def world_clock() -> Iterator[None]:
    """Every kind's clock says NOW while a call runs, whatever the date or zone of the machine.

    Calls may overlap, so the clock goes back only when the last of them ends."""
    if not _CLOCKS[0]:
        _freeze()
    _CLOCKS[0] += 1
    try:
        yield
    finally:
        _CLOCKS[0] -= 1
        if not _CLOCKS[0]:
            _thaw()


@dataclass
class Stack:
    world: World
    service: McpService
    db: Database
    apps: dict[str, App]
    servers: dict[str, Callable[[httpx.Request], httpx.Response]] = field(default_factory=dict)
    sent: list[httpx.Request] = field(default_factory=list)
    busy: dict[str, int] = field(default_factory=dict)
    # By host: what to do instead of answering from the world.
    broken: dict[str, Misbehavior] = field(default_factory=dict)
    # Rewrites every JSON answer of every app before MCParr reads it (see ``numbers_for_ids``).
    rewrite: Callable[[Any], Any] | None = None
    _open: Client | None = field(default=None, repr=False)

    @classmethod
    def build(
        cls,
        tmp_path: Path,
        world: World,
        apps: Mapping[str, App] | None = None,
        masking: Mapping[str, Any] | None = None,
    ) -> Stack:
        chosen = dict(ALL_APPS if apps is None else apps)
        instances: list[dict[str, Any]] = []
        env: dict[str, str] = {}
        db = Database(tmp_path / "mcparr.db")
        for app in chosen.values():
            entry: dict[str, Any] = {"kind": app.kind, "name": app.instance}
            if app.url:
                entry["url"] = app.url
            if app.friendly:
                entry["friendly_name"] = app.friendly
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
            yaml.safe_dump(
                json.loads(
                    json.dumps(
                        {
                            # What a call takes of the apps depends on the calls before it, so the
                            # worlds keep no snapshots: tests/test_snapshots*.py hold those.
                            "server": {"keep_snapshots": False},
                            "instances": instances,
                            **({"masking": masking} if masking else {}),
                        }
                    )
                )
            ),
            encoding="utf-8",
        )
        # The installation's secret is the same in every stack, so a download code is too.
        with mock.patch("mcparr.credentials.secrets.token_bytes", lambda n: b"\x2a" * n):
            runtime = load_runtime(
                tmp_path,
                kinds={k: v.schema for k, v in KINDS.items()},
                tools=tool_names(KINDS),
                env=env,
                create_credentials=True,
                masking=capabilities(KINDS),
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
        # The kinds say when a session ends by the world's clock, so the store that keeps it reads
        # that clock too, as both read one in real use. By the machine's clock every session would
        # have ended an hour after NOW, and each call would log in again.
        stack.service.login_locks.sessions._clock = NOW.timestamp
        _note_busy_reads(stack.service, db, stack.busy)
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
        answer = server(request)
        if self.rewrite is None or "json" not in answer.headers.get("content-type", ""):
            return answer
        return httpx.Response(
            answer.status_code,
            json=self.rewrite(answer.json()),
            headers=[
                (k, v) for k, v in answer.headers.multi_items() if k.lower() != "content-length"
            ],
        )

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
        # Lidarr's album list is kept a minute in the process: a made-up world is read afresh by
        # each call, and an answer must not hold the age of a list.
        key = _call_key(tool, arguments)
        for _ in range(BUSY_READS):
            lidarr.forget_albums()
            mediabrowser.forget_scans()
            before = self.busy.get(key, 0)
            with world_clock():
                reply = await self._call(tool, **arguments)
            if self.busy.get(key, 0) == before:
                return reply
        raise AssertionError(
            f"the database was busy in each of {BUSY_READS} reads of {tool}: there is no answer"
        )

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


def steady_text(reply: Reply) -> str:
    """The text of an answer without ``installed_version``, which MCParr leaves null for a call
    that finds another call already reading it (it reads once at a time, on purpose)."""
    return re.sub(r'"installed_version":(null|"[^"]*")', "", reply.text)


def numbers_for_ids(node: Any) -> Any:
    """The same JSON with each id that is written as digits sent as a number, as some apps do:
    Plex, Tracearr and Seerr write a library key as text or as a number depending on the version."""
    if isinstance(node, dict) and {"result", "error"} <= node.keys():
        return node  # a JSON-RPC envelope (Deluge): its id is the protocol's, not an item's
    if isinstance(node, dict):
        return {
            k: int(v)
            if isinstance(v, str)
            and v.isdigit()
            and len(v) < 16
            and re.search(r"(id|key)s?$", k, re.I)
            else numbers_for_ids(v)
            for k, v in node.items()
        }
    if isinstance(node, list):
        return [numbers_for_ids(v) for v in node]
    return node
