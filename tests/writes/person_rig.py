"""The server of :mod:`writes.preview_rig` on a real socket, so that a client can be asked, with a
scripted person who answers and the Sonarr action set to need one."""

from __future__ import annotations

import contextlib
import socket
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import anyio
import httpx2
import mcp_types as types
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from mcparr.http import HttpApp
from mcparr.writes.elicit import PersonAsker
from writes.preview_rig import ARGUMENTS, NAME, SWITCHES, Rig, document

CLIENT = "scripted"
PERSON: dict[str, Any] = {
    **SWITCHES,
    "confirmers": {NAME: "person"},
    "person_clients": [CLIENT],
}


def person_document(writes: dict[str, Any] | None = None) -> dict[str, Any]:
    found = document(PERSON if writes is None else writes)
    found["server"]["allowed_hosts"] = ["127.0.0.1"]
    return found


class Clock:
    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


async def nothing() -> None:
    pass


@dataclass
class Person:
    """A scripted person: once asked, does ``meanwhile``, then ``seconds`` later on the asker's
    clock gives ``action`` and ``content``."""

    action: str = "accept"
    content: dict[str, Any] | None = field(default_factory=lambda: {"decision": "Run"})
    seconds: float = 3.0
    meanwhile: Callable[[], Any] = nothing
    clock: Clock = field(default_factory=Clock)
    asked: list[str] = field(default_factory=list)

    async def __call__(self, context: Any, params: types.ElicitRequestParams) -> Any:
        assert isinstance(params, types.ElicitRequestFormParams)
        self.asked.append(params.message)
        await self.meanwhile()
        self.clock.now += self.seconds
        return types.ElicitResult.model_validate(
            {"action": self.action, "content": self.content}, by_name=False
        )


class Hanging(Person):
    """A person who is asked and answers only once :meth:`answer` is called."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.arrived = anyio.Event()
        self._go = anyio.Event()
        self.meanwhile = self._wait

    async def _wait(self) -> None:
        self.arrived.set()
        await self._go.wait()

    def answer(self) -> None:
        self._go.set()


def of_a_person(text: str) -> str:
    """A refusal as it is said where a person confirms: the assistant saw no preview."""
    return text.replace("preview again", "call again")


def said(result: types.CallToolResult) -> str:
    return "\n".join(b.text for b in result.content if isinstance(b, types.TextContent))


@dataclass
class Served:
    rig: Rig
    url: str
    patch: pytest.MonkeyPatch = field(default_factory=pytest.MonkeyPatch)

    @property
    def harness(self) -> Any:
        assert self.rig.service.harness is not None
        return self.rig.service.harness

    @contextlib.asynccontextmanager
    async def client(
        self,
        person: Person | None = None,
        *,
        who: str = "local",
        name: str = CLIENT,
        mode: str = "legacy",
    ) -> AsyncIterator[Client]:
        if person is not None:
            self.harness.person.asker = PersonAsker(clock=person.clock)
        http = httpx2.AsyncClient(
            headers={"authorization": f"Bearer {self.rig.values[who]}"}, timeout=30
        )
        info = types.Implementation(name=name, version="1")
        async with (
            http,
            Client(
                streamable_http_client(self.url, http_client=http),
                mode=mode,
                elicitation_callback=person,
                client_info=info,
            ) as client,
        ):
            yield client

    async def ask(
        self, client: Client, arguments: dict[str, Any] | None = None
    ) -> types.CallToolResult:
        return await client.call_tool(NAME, dict(ARGUMENTS) if arguments is None else arguments)


def make_rig(
    data: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    config: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Rig:
    return Rig(data, monkeypatch, config=person_document() if config is None else config, **kwargs)


@contextlib.asynccontextmanager
async def serving(rig: Rig, *, tasks: bool = True) -> AsyncIterator[Served]:
    """``rig`` served over a socket, with the tasks a server runs for actions."""
    app = HttpApp(rig.service.server, lambda: rig.service.runtime, tokens=lambda: rig.watch.current)
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        uv = uvicorn.Server(uvicorn.Config(app, log_config=None, timeout_graceful_shutdown=1))
        async with anyio.create_task_group() as group:
            group.start_soon(uv.serve, [sock])
            with anyio.fail_after(30):
                while not uv.started:
                    await anyio.sleep(0.005)
            if tasks:
                rig.service.run_action_tasks(group)
            try:
                with anyio.fail_after(60):  # a question that is never answered fails the test
                    yield Served(rig, f"http://127.0.0.1:{port}/mcp")
            finally:
                with anyio.CancelScope(shield=True):
                    await rig.service.close_actions()
                uv.should_exit = True
