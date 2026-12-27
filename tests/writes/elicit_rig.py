"""A small stand-in for the harness of actions, over the real HTTP server and scripted clients.

The action is a fixture that only the tests register. Its app is a fake that counts what it gets.
"""

from __future__ import annotations

import contextlib
import socket
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import httpx
import httpx2
import mcp_types as types
import pytest
import uvicorn
from fake_kinds import FAKE_SERVICE_KINDS
from mcp import Client
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client
from mcp.server.context import ServerRequestContext
from test_service import ARR, Setup, make_setup

from mcparr.http import HttpApp
from mcparr.service import McpService, _call_token
from mcparr.tokens import make_token
from mcparr.writes.classes import ActionClass, Confirmer, Tier
from mcparr.writes.elicit import (
    NEEDS_PERSON,
    Approved,
    BeforeAsk,
    Busy,
    Pending,
    PersonAsker,
    PersonSettings,
    Refused,
    build_prompt,
    can_ask,
    session_of,
    state_refused,
)
from mcparr.writes.spec import ActionSpec, Change, Plan, Target
from mcparr.writes.token import Binding, PreviewError, PreviewStore, Replay
from writes.action_fixtures import action, register

ACTION = "fakearr_set_flag"
DONE = "done"
APP_URL = "http://192.0.2.1:8989"


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


class FakeApp:
    """Counts what reaches it."""

    def __init__(self) -> None:
        self.reads = 0
        self.writes = 0
        self.title = "A made-up series"
        self.client = httpx.AsyncClient(transport=httpx.MockTransport(self._handle))

    def _handle(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            self.reads += 1
            return httpx.Response(200, json={"title": self.title, "flag": False})
        self.writes += 1
        return httpx.Response(202)

    async def plan(self) -> Plan:
        item = (await self.client.get(f"{APP_URL}/item")).json()
        return Plan(
            target=Target("tvdb:1", item["title"], "series/made-up"),
            changes=(Change("flag", item["flag"], True),),
            facts={"flag": item["flag"]},
        )

    async def write(self) -> None:
        await self.client.put(f"{APP_URL}/item")


def text_of(result: types.CallToolResult) -> str:
    [content] = result.content
    assert isinstance(content, types.TextContent)
    return content.text


def _result(text: str, *, error: bool = False) -> types.CallToolResult:
    return types.CallToolResult(content=[types.TextContent(type="text", text=text)], is_error=error)


class Rig(McpService):
    """The service with the fixture action answered as the harness will answer it."""

    app: FakeApp
    store: PreviewStore
    asker: PersonAsker
    settings: PersonSettings
    spec: ActionSpec
    answers: list[object]
    versions: list[str]
    hidden: set[str]
    """The names of the tokens the action is not offered to."""
    preview_seconds: int
    before_ask: BeforeAsk | None

    def _seal_actions(self) -> None:
        """These tests install the seal with what they offer."""

    def _action_offered(self, ctx: ServerRequestContext[Any], name: str) -> bool:
        return name == ACTION and _call_token(ctx)[1] not in self.hidden

    def _preview_seconds(self) -> int:
        return self.preview_seconds

    async def _call_tool(
        self, ctx: ServerRequestContext[Any], params: types.CallToolRequestParams
    ) -> Any:
        if params.name != ACTION or state_refused() or not self._action_offered(ctx, params.name):
            return await super()._call_tool(ctx, params)
        self.versions.append(ctx.session.protocol_version)
        arguments = dict(params.arguments or {})
        token = arguments.pop("confirm_token", None)
        binding = Binding(
            tool=ACTION,
            instance="main",
            origin=APP_URL,
            action_class=ActionClass.LOCAL,
            token_id=_call_token(ctx)[0] or "no-token",
            tier=Tier.LOCAL,
            arguments=arguments,
            session=session_of(ctx),
        )
        if token is None:
            if not can_ask(ctx, self.settings.person_clients):
                return _result(NEEDS_PERSON, error=True)
            plan = await self.app.plan()
            return _result(self.store.issue(binding, plan, confirmer=Confirmer.PERSON).token)
        try:
            async with self.store.confirming(token, binding) as turn:
                if isinstance(turn, Replay):
                    return _result(turn.answer)
                prompt = build_prompt(
                    instance="main", action=self.spec, plan=turn.plan, mask=lambda text: text
                )
                answer = await self.asker.ask(
                    ctx, params, turn, prompt, self.settings, self.before_ask
                )
                self.answers.append(answer)
                if isinstance(answer, Pending):
                    return answer.result
                if isinstance(answer, Busy):
                    return _result(answer.message, error=True)
                if isinstance(answer, Refused):
                    if not answer.parked:
                        turn.settle(answer.message)
                    return _result(answer.message, error=True)
                assert isinstance(answer, Approved)
                assert turn.check_state(await self.app.plan())
                turn.sending()
                await self.app.write()
                turn.settle(DONE)
                return _result(DONE)
        except PreviewError as error:
            return _result(str(error), error=True)


Reply = Callable[[types.ElicitRequestParams], Awaitable[types.ElicitResult | types.ErrorData]]


@dataclass
class Person:
    """A scripted person: after ``seconds`` on the rig's clock, gives ``action`` and ``content``."""

    clock: Clock
    action: str = "accept"
    content: dict[str, Any] | None = field(default_factory=lambda: {"decision": "Run"})
    seconds: float = 3.0
    asked: list[types.ElicitRequestFormParams] = field(default_factory=list)
    first: Callable[[], None] = lambda: None

    async def __call__(self, context: Any, params: types.ElicitRequestParams) -> Any:
        assert isinstance(params, types.ElicitRequestFormParams)
        self.asked.append(params)
        self.first()
        self.clock.now += self.seconds
        return types.ElicitResult.model_validate(
            {"action": self.action, "content": self.content}, by_name=False
        )


@dataclass
class Running:
    setup: Setup
    service: Rig
    app: FakeApp
    clock: Clock
    url: str
    tokens: dict[str, str]

    @contextlib.asynccontextmanager
    async def client(
        self,
        mode: str,
        reply: Any = None,
        *,
        token: str = "laptop",  # noqa: S107 - the name of a token, not one
        name: str = "scripted",
    ) -> AsyncIterator[Client]:
        http = httpx2.AsyncClient(
            headers={"authorization": f"Bearer {self.tokens[token]}"}, timeout=30
        )
        info = types.Implementation(name=name, version="1")
        async with (
            http,
            Client(
                streamable_http_client(self.url, http_client=http),
                mode=mode,
                elicitation_callback=reply,
                client_info=info,
            ) as client,
        ):
            yield client

    async def preview(self, client: Client) -> str:
        result = await client.call_tool(ACTION, {})
        assert not result.is_error, text_of(result)
        return text_of(result)

    async def confirm(self, client: Client, token: str) -> types.CallToolResult:
        return await client.call_tool(ACTION, {"confirm_token": token})

    async def round(
        self,
        client: Client,
        token: str,
        responses: types.InputResponses | None = None,
        state: str | None = None,
    ) -> types.CallToolResult | types.InputRequiredResult:
        """One leg of a 2026-07-28 confirmation, without the client's own driver."""
        return await client.session.call_tool(
            ACTION,
            {"confirm_token": token},
            input_responses=responses,
            request_state=state,
            allow_input_required=True,
        )


def declare(monkeypatch: pytest.MonkeyPatch, elicitation: types.ElicitationCapability) -> None:
    """Every client made from now on declares exactly this."""

    def capabilities(self: ClientSession, version: str) -> types.ClientCapabilities:
        return types.ClientCapabilities(elicitation=elicitation)

    monkeypatch.setattr(ClientSession, "_build_capabilities", capabilities)


@contextlib.asynccontextmanager
async def running(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    settings: PersonSettings | None = None,
    wait: Callable[[float], anyio.CancelScope] = anyio.move_on_after,
) -> AsyncIterator[Running]:
    spec = action(confirmer=Confirmer.PERSON)
    register(monkeypatch, spec)
    server = {"http_transport": {"enabled": True}, "allowed_hosts": ["127.0.0.1"]}
    setup = make_setup(tmp_path, {"instances": [ARR], "server": server})
    tokens = {name: make_token(tmp_path, name) for name in ("laptop", "phone")}
    runtime = setup.load()
    service = Rig(
        runtime=runtime,
        kinds=FAKE_SERVICE_KINDS,
        db=setup.db,
        health=setup.health,
        transport=httpx.MockTransport(setup.net.handler),
        writes_enabled=True,
    )
    clock = Clock()
    service.app, service.spec, service.answers, service.versions = FakeApp(), spec, [], []
    service.store = PreviewStore(clock=clock)
    service.hidden, service.preview_seconds = set(), service.store.preview_seconds
    service.before_ask = None
    service.seal_state(offered=service._action_offered, preview_seconds=service._preview_seconds)
    service.asker = PersonAsker(clock=clock, wait=wait)
    service.settings = settings or PersonSettings(person_clients=frozenset({"scripted"}))
    app = HttpApp(service.server, lambda: runtime, None, setup.db)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        # uvicorn's own logging setup would cut its loggers off for every later test.
        uv = uvicorn.Server(uvicorn.Config(app, log_config=None, timeout_graceful_shutdown=1))
        async with anyio.create_task_group() as group:
            group.start_soon(uv.serve, [sock])
            with anyio.fail_after(30):
                while not uv.started:
                    await anyio.sleep(0.005)
            try:
                url = f"http://127.0.0.1:{port}/mcp"
                with anyio.fail_after(60):  # a question that is never answered fails the test
                    yield Running(setup, service, service.app, clock, url, tokens)
            finally:
                uv.should_exit = True
