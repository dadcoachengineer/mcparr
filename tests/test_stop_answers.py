"""A stop lets the server go when the answers of the calls it ended are written (#552).

Each stage between the end of a call and the last byte of its answer is held by the test, one at a
time, and the clock of the event loop is moved on past the old fixed time: a stage that takes long
on a busy machine is made to, and no time has to pass."""

from __future__ import annotations

import socket
import threading
from collections.abc import Callable, Coroutine, MutableMapping
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
import yaml
from loop_clock import loop_clock
from test_http import INITIALIZE
from test_stop import _app, _Captured, _free_port, _web_call, _write_server

from mcparr import cli
from mcparr.db import Database
from mcparr.http import HttpApp
from mcparr.kinds import KINDS
from mcparr.service import McpService
from mcparr.stop import ANSWERED_KEY, ANSWERS_SECONDS, StopGuard

pytestmark = pytest.mark.anyio

STAGES = ["the end of the call", "the entry in Activity", "the writing of the event stream"]


class _Hold:
    """A stage that waits until the test lets it go."""

    def __init__(self) -> None:
        self.entered = anyio.Event()
        self.gate = anyio.Event()
        self.armed = False  # once the call is in flight: the requests before it are not held

    async def __call__(self) -> None:
        self.entered.set()
        await self.gate.wait()


def _plant(patch: pytest.MonkeyPatch, stage: str, hold: _Hold) -> None:
    if stage == STAGES[0]:
        ran = McpService._run_called

        async def run_called(self: McpService, *args: Any) -> Any:
            result = await ran(self, *args)
            await hold()
            return result

        patch.setattr(McpService, "_run_called", run_called)
    elif stage == STAGES[1]:
        record = McpService._record

        async def recorded(self: McpService, *args: Any) -> Any:
            await hold()
            return await record(self, *args)

        patch.setattr(McpService, "_record", recorded)
    else:

        class Slow(HttpApp):
            async def _request(self, scope: Any, receive: Any, send: Any) -> None:
                held = False

                async def sent(message: MutableMapping[str, Any]) -> None:
                    nonlocal held
                    if hold.armed and message["type"] == "http.response.body" and not held:
                        held = True
                        await hold()
                    await send(message)

                await super()._request(scope, receive, sent)

        patch.setattr(cli, "HttpApp", Slow)


async def _stop_during_a_call(
    tmp_path: Path,
    stage: str,
    check: Callable[[_Captured, _Hold, anyio.Event, list[str]], Coroutine[Any, Any, None]],
) -> list[str]:
    """Run the server, call a tool the app never answers, stop it, and hand ``check`` the server,
    the stage's hold, the event of the server's end and the client's answers."""
    port = _free_port()
    token = _write_server(tmp_path, port)
    app = socket.create_server(("127.0.0.1", 0))
    config = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
    config["instances"] = [
        {"name": "flare", "kind": "flaresolverr", "url": f"http://127.0.0.1:{app.getsockname()[1]}"}
    ]
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    _Captured.instances = []
    stop, finished, hold = anyio.Event(), anyio.Event(), _Hold()
    answers: list[str] = []
    url = f"http://127.0.0.1:{port}/mcp"
    headers = {
        "authorization": f"Bearer {token}",
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }

    def call() -> None:
        opened = httpx.post(url, headers=headers, timeout=120, json=INITIALIZE)
        headers["mcp-session-id"] = opened.headers["mcp-session-id"]
        httpx.post(
            url,
            headers=headers,
            timeout=120,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )
        try:
            reply = httpx.post(
                url,
                headers=headers,
                timeout=120,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "flaresolverr_health", "arguments": {}},
                },
            )
            answers.append(reply.text)
        except httpx.HTTPError as error:
            answers.append(f"no answer: {type(error).__name__}")

    async def serve() -> None:
        await cli.serve_http(tmp_path, kinds=KINDS, env={}, stop=stop)
        finished.set()

    accepted: list[socket.socket] = []

    def accept() -> None:
        connection, _ = app.accept()
        accepted.append(connection)

    try:
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(cli, "Server", _Captured)
            _plant(patch, stage, hold)
            async with anyio.create_task_group() as group:
                group.start_soon(serve)
                with anyio.fail_after(60):
                    while not _Captured.instances or not _Captured.instances[0].started:
                        await anyio.sleep(0.01)
                threading.Thread(target=call, daemon=True).start()
                with anyio.fail_after(60):
                    await anyio.to_thread.run_sync(accept)  # the call is in flight
                hold.armed = True
                stop.set()
                with anyio.fail_after(60):
                    await hold.entered.wait()
                await check(_Captured.instances[0], hold, finished, answers)
                hold.gate.set()
                with anyio.fail_after(60):
                    await finished.wait()
    finally:
        for connection in accepted:
            connection.close()
        app.close()
    with anyio.fail_after(60):
        while not answers:
            await anyio.sleep(0.01)
    return answers


@pytest.mark.parametrize("stage", STAGES)
async def test_the_server_is_held_for_an_answer_that_is_slow_in_any_stage(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stage: str
) -> None:
    # What is left of the limit after the jump is all the real time there is to write the answer,
    # disk and all: a long limit, so that a loaded machine is not what is tested. The limit's
    # own length is what the next test says.
    monkeypatch.setattr(cli, "ANSWERS_SECONDS", 60.0)
    held_at_the_old_time: list[bool] = []

    async def check(
        server: _Captured, hold: _Hold, finished: anyio.Event, answers: list[str]
    ) -> None:
        with loop_clock() as clock:
            # Past the 0.5 and 0.1 seconds the server once waited, and short of the new limit.
            await clock.forward(ANSWERS_SECONDS / 2)
        held_at_the_old_time.append(not server.should_exit)

    answers = await _stop_during_a_call(tmp_path, stage, check)
    assert held_at_the_old_time == [True]
    [answer] = answers
    assert "interrupted: MCParr is stopping" in answer
    lines = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    assert not any("not written" in m for m in lines)


async def test_an_answer_that_is_never_written_is_given_up_and_the_line_says_so(
    tmp_path: Path,
) -> None:
    given_up: list[bool] = []

    async def check(
        server: _Captured, hold: _Hold, finished: anyio.Event, answers: list[str]
    ) -> None:
        with loop_clock() as clock:
            await clock.forward(ANSWERS_SECONDS + 1)
            with anyio.fail_after(60):
                while not server.should_exit:
                    await anyio.sleep(0.01)
            given_up.append(server.should_exit and not answers)

    await _stop_during_a_call(tmp_path, STAGES[2], check)
    assert given_up == [True]
    lines = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    [line] = [m for m in lines if "stop cut something off" in m]
    assert "1 answer not written within 2 seconds" in line
    assert "1 tool call ended: flaresolverr_health" in line


async def test_a_stop_without_a_call_does_not_wait_for_answers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The limit is made an hour: a stop that waited for anything would not end in a minute.
    monkeypatch.setattr(cli, "ANSWERS_SECONDS", 3600)
    port = _free_port()
    _write_server(tmp_path, port)
    _Captured.instances = []
    stop, finished = anyio.Event(), anyio.Event()

    async def serve() -> None:
        await cli.serve_http(tmp_path, kinds=KINDS, env={}, stop=stop)
        finished.set()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "Server", _Captured)
        async with anyio.create_task_group() as group:
            group.start_soon(serve)
            with anyio.fail_after(60):
                while not _Captured.instances or not _Captured.instances[0].started:
                    await anyio.sleep(0.01)
            stop.set()
            with anyio.fail_after(60):
                await finished.wait()


async def test_a_request_is_answered_when_the_last_of_its_response_is_sent(
    tmp_path: Path,
) -> None:
    sent_last = anyio.Event()
    scopes: list[Any] = []

    async def answering_then_lingering(scope: Any, receive: Any, send: Any) -> None:
        scopes.append(scope)
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"a", "more_body": True})
        assert not scope[ANSWERED_KEY].is_set()
        await send({"type": "http.response.body", "body": b"", "more_body": False})
        sent_last.set()
        await anyio.sleep_forever()

    outside = anyio.CancelScope()
    async with anyio.create_task_group() as group:
        group.start_soon(_web_call, _app(tmp_path, answering_then_lingering), [], outside)
        with anyio.fail_after(60):
            await sent_last.wait()
        # The handler is still running, and the request is answered.
        assert scopes[0][ANSWERED_KEY].is_set()
        outside.cancel()


async def test_a_request_that_ends_without_an_answer_is_over_for_a_stop_too(
    tmp_path: Path,
) -> None:
    entered = anyio.Event()
    scopes: list[Any] = []

    async def hanging(scope: Any, receive: Any, send: Any) -> None:
        scopes.append(scope)
        entered.set()
        await anyio.sleep_forever()

    outside = anyio.CancelScope()
    async with anyio.create_task_group() as group:
        group.start_soon(_web_call, _app(tmp_path, hanging), [], outside)
        with anyio.fail_after(60):
            await entered.wait()
        assert not scopes[0][ANSWERED_KEY].is_set()
        outside.cancel()
    assert scopes[0][ANSWERED_KEY].is_set()


def test_the_line_counts_in_the_plural_when_there_are_many() -> None:
    guard = StopGuard()
    guard.calls_cut(["sonarr_status", "radarr_status"])
    guard.answers_unwritten(2)
    assert "2 tool calls ended: sonarr_status, radarr_status" in guard._line(forced=False)
    assert "2 answers not written within 2 seconds" in guard._line(forced=False)
